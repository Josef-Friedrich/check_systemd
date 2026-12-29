#!/usr/bin/env python3

"""
``check_system`` is a `Nagios <https://www.nagios.org>`_ / `Icinga
<https://icinga.com>`_ monitoring plugin to check systemd. This Python script
will report a degraded system to your monitoring solution. It can also be used
to monitor individual systemd services (with the ``-u, --unit`` parameter) and
timers units (with the ``-t, --dead-timers`` parameter).

To learn more about the project, please visit the repository on `Github
<https://github.com/Josef-Friedrich/check_systemd>`_.

Monitoring scopes
=================

* ``units``: State of unites
* ``timers``: Timers
* ``startup_time``: Startup time
* ``performance_data``: Performance data

Data sources
============

* D-Bus (``dbus``)
* Command line interface (``cli``)

This plugin embeds the required code from `mplugin
<https://github.com/Josef-Friedrich/mplugin>`_. Its class model separates data
acquisition, evaluation and presentation using ``Resource``, ``Context`` and
``Summary``. ``check_systemd`` extends these classes in the following
subclasses:

Acquisition (``Resource``)
==========================

* :class:`UnitsResource` (``context=units``)
* :class:`TimersResource` (``context=timers``)
* :class:`StartupTimeResource` (``context=startup_time``)
* :class:`PerformanceDataResource` (``context=performance_data``)

Evaluation (``Context``)
========================

* :class:`UnitsContext` (``context=units``)
* :class:`TimersContext` (``context=timers``)
* :class:`StartupTimeContext` (``context=timers``)
* :class:`PerformanceDataContext` (``context=performance_data``)

Presentation (``Summary``)
==========================

* :class:`SystemdSummary`
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from abc import abstractmethod
from collections.abc import Generator, Iterable, Iterator, MutableSequence, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import (
    Any,
    Generic,
    Literal,
    NamedTuple,
    TypeVar,
    cast,
    get_args,
    overload,
)

# isort: off
# BEGIN EMBEDDED MPLUGIN
# Source: https://github.com/Josef-Friedrich/mplugin
# Git commit: 1f4102d2ace9e298751db057a3ee850c45a574ed
# Modified for check_systemd: 2026-12-29; see LICENSE.mplugin.

import collections
import functools
import importlib
import io
import logging
import numbers
import os
import re
import sys
import traceback
import typing
from logging import StreamHandler


class CheckError(RuntimeError):
    """Abort check execution.

    This exception should be raised if a plugin is unable to determine the
    system status. Raising this exception will cause the plugin to display the
    exception’s argument and exit with an ``UNKNOWN`` (``3``) status.
    """


class Timeout(RuntimeError):
    """Maximum check run time exceeded.

    This exception is raised internally by ``mplugin`` if the runtime check takes
    longer than allowed. The check is aborted and the plugin exits with an
    ``UNKNOWN`` (``3``) status.
    """


class ServiceState:
    """Represent a monitoring plugin state and its exit code.

    Each state has two constant attributes:

    - :attr:`code` is the corresponding exit code.
    - :attr:`text` is the short text representation which is printed for
      example at the beginning of the summary line.

    :param code: The Plugin API compliant exit code. Must be ``0``, ``1``, ``2`` or ``3``.
    :param text: The short text representation that is printed, for example, at
        the beginning of the summary line.
    """

    code: int
    """The Plugin API compliant exit code. Must be ``0``, ``1``, ``2`` or ``3``."""

    text: str
    """The short text representation that is printed, for example, at
    the beginning of the summary line."""

    def __init__(self, code: int, text: str) -> None:
        self.code = code
        self.text = text

    def __str__(self) -> str:
        """Plugin-API compliant text representation."""
        return self.text

    def __int__(self) -> int:
        """The Plugin API compliant exit code."""
        return self.code

    def __gt__(self, other: typing.Any) -> bool:
        return (
            hasattr(other, "code")
            and isinstance(other.code, int)
            and self.code > other.code
        )

    def __eq__(self, other: object) -> bool:
        return (
            hasattr(other, "code")
            and isinstance(other.code, int)
            and self.code == other.code
            and hasattr(other, "text")
            and isinstance(other.text, str)
            and self.text == other.text
        )

    def __hash__(self) -> int:
        return hash((self.code, self.text))

    @staticmethod
    def worst(states: list[ServiceState]) -> ServiceState:
        """Return the state with the highest exit code, or :obj:`ok` if empty."""
        return functools.reduce(lambda a, b: max(b, a), states, ok)

    @staticmethod
    def state(exit_code: int) -> ServiceState:
        """
        Convert an exit code to a ServiceState.

        :param exit_code: The exit code to convert. Must be ``0``, ``1``, ``2`` or ``3``.

        :return: The corresponding state: :obj:`ok`, :obj:`warning`,
            :obj:`critical`, or :obj:`unknown`.

        :raises CheckError: If *exit_code* is not one of ``0``, ``1``, ``2``
            or ``3``.
        """
        if exit_code == 0:
            return ok
        elif exit_code == 1:
            return warning
        elif exit_code == 2:
            return critical
        elif exit_code == 3:
            return unknown
        raise CheckError(f"Exit code {exit_code} is > 3")


ok: ServiceState = ServiceState(0, "ok")


warning: ServiceState = ServiceState(1, "warning")


critical: ServiceState = ServiceState(2, "critical")


unknown: ServiceState = ServiceState(3, "unknown")


RangeSpec = typing.Union[str, int, float, "Range"]


class Range:
    """Represents a threshold range.

    The general format is ``[@][start:][end]``. ``start:`` may be omitted if
    ``start==0``. ``~:`` means that start is negative infinity. If ``end`` is
    omitted, infinity is assumed. To invert the match condition, prefix
    the range expression with ``@``.

    .. seealso::

        See the
        `Monitoring Plugin Guidelines Repository <https://github.com/monitoring-plugins/monitoring-plugin-guidelines/blob/main/definitions/01.range_expressions.md>`__
        or the
        `Monitoring Plugins Development Guidelines <https://www.monitoring-plugins.org/doc/guidelines.html#THRESHOLDFORMAT>`__
        for details.

    :param spec: A range string, number, or another :class:`Range`. A numeric
        specification sets the range from zero to that number.
    :param invert: If true, values inside the inclusive bounds do not match.
    :param start: The (inclusive) start point on a numeric scale (possibly
        negative or negative infinity).
    :param end: The (inclusive) end point on a numeric scale (possibly
        negative or positive infinity).
    :raises ValueError: If *spec* is combined with explicit bounds or
        *invert*, the specification is invalid, or the start exceeds the end.
    """

    invert: bool
    """Whether values inside the inclusive bounds fail to match."""

    start: float
    """The (inclusive) start point on a numeric scale (possibly negative or
    negative infinity)."""

    end: float
    """The (inclusive) end point on a numeric scale (possibly negative or
    positive infinity)."""

    def __init__(
        self,
        spec: RangeSpec | None = None,
        invert: bool | None = None,
        start: float | None = None,
        end: float | None = None,
    ) -> None:
        """Creates a Range object according to `spec`."""

        if spec is not None and not (invert is None and start is None and end is None):
            raise ValueError("Specify spec OR invert, start, end! not both")

        if isinstance(spec, Range):
            self.invert = spec.invert
            self.start = spec.start
            self.end = spec.end

        elif isinstance(spec, (int, float)):
            self.invert = False
            self.start = 0
            self.end = spec

        elif spec is None and not (invert is None and start is None and end is None):
            if invert is not None:
                self.invert = invert
            else:
                self.invert = False

            if start is not None:
                self.start = start
            else:
                self.start = 0

            if end is not None:
                self.end = end
            else:
                self.end = float("inf")
        else:
            if spec is None:
                spec = ""
            self.start, self.end, self.invert = Range._parse(str(spec))
        Range._verify(self.start, self.end)

    @classmethod
    def _parse(cls, spec: str) -> tuple[float, float, bool]:
        invert = False
        start: float
        start_str: str
        end: float
        end_str: str
        if spec.startswith("@"):
            invert = True
            spec = spec[1:]
        if ":" in spec:
            start_str, end_str = spec.split(":")
        else:
            start_str, end_str = "", spec
        if start_str == "~":
            start = float("-inf")
        else:
            start = cls._parse_atom(start_str, 0)
        end = cls._parse_atom(end_str, float("inf"))
        return start, end, invert

    @staticmethod
    def _parse_atom(atom: str, default: float) -> float:
        if atom == "":
            return default
        if "." in atom:
            return float(atom)
        return int(atom)

    @staticmethod
    def _verify(start: float, end: float) -> None:
        """Throws ValueError if the range is not consistent."""
        if start > end:
            raise ValueError(f"start {start} must not be greater than end {end}")

    def match(self, value: float) -> bool:
        """Test whether a value matches the range.

        For a normal range, values inside the inclusive bounds match. For an
        inverted range, values outside the bounds match. The ``in`` operator
        uses the same test.

        :param value: Value to test.
        :returns: ``True`` if the value matches.
        """
        if value < self.start:
            return False ^ self.invert
        if value > self.end:
            return False ^ self.invert
        return True ^ self.invert

    def __contains__(self, value: float) -> bool:
        return self.match(value)

    def _format(self, omit_zero_start: bool = True) -> str:
        result: list[str] = []
        if self.invert:
            result.append("@")
        if self.start == float("-inf"):
            result.append("~:")
        elif not omit_zero_start or self.start != 0:
            result.append(f"{self.start}:")
        if self.end != float("inf"):
            result.append(f"{self.end}")
        return "".join(result)

    def __str__(self) -> str:
        """Human-readable range specification."""
        return self._format()

    def __repr__(self) -> str:
        """Parseable range specification."""
        return f"Range({str(self)!r})"

    def __eq__(self, value: object) -> bool:
        if not isinstance(value, Range):
            return False
        return (
            self.invert == value.invert
            and self.start == value.start
            and self.end == value.end
        )

    @property
    def violation(self) -> str:
        """Human-readable description why a value does not match."""
        return f"outside range {self._format(False)}"


class _Output:
    ILLEGAL = "|"

    logchan: StreamHandler[io.StringIO]
    verbose: int
    status: str
    out: list[str]
    warnings: list[str]
    longperfdata: list[str]

    def __init__(self, logchan: StreamHandler[io.StringIO], verbose: int = 0) -> None:
        self.logchan = logchan
        self.verbose = verbose
        self.status = ""
        self.out = []
        self.warnings = []
        self.longperfdata = []

    def add(self, check: Check) -> None:
        self.status = self.format_status(check)
        if self.verbose == 0:
            perfdata = self.format_perfdata(check)
            if perfdata:
                self.status += " " + perfdata
        else:
            self.add_longoutput(check.verbose)
            self.longperfdata.append(self.format_perfdata(check))

    def format_status(self, check: Check) -> str:
        if check.name:
            name_prefix = check.name.upper() + " "
        else:
            name_prefix = ""
        summary_str = check.summary.strip()
        return self._screen_chars(
            "{}{}{}".format(
                name_prefix,
                str(check.state).upper(),
                " - " + summary_str if summary_str else "",
            ),
            "status line",
        )

    def format_perfdata(self, check: Check) -> str:
        if not check.perfdata:
            return ""
        out = " ".join(check.perfdata)
        return "| " + self._screen_chars(out, "perfdata")

    def add_longoutput(self, text: str | list[str] | tuple[str, ...]) -> None:
        if isinstance(text, (list, tuple)):
            for line in text:
                self.add_longoutput(line)
        else:
            self.out.append(self._screen_chars(text, "long output"))

    def __str__(self) -> str:
        output: list[str] = [
            elem
            for elem in [self.status]
            + self.out
            + [self._screen_chars(self.logchan.stream.getvalue(), "logging output")]
            + self.warnings
            + self.longperfdata
            if elem
        ]
        return "\n".join(output) + "\n"

    @staticmethod
    def _filter_output(output: str, filtered: str) -> str:
        """Filters out characters from output"""
        for char in filtered:
            output = output.replace(char, "")
        return output

    def _screen_chars(self, text: str, where: str) -> str:
        text = text.rstrip("\n")
        screened = _Output._filter_output(text, self.ILLEGAL)
        if screened != text:
            self.warnings.append(
                self._illegal_chars_warning(where, set(text) - set(screened))
            )
        return screened

    @staticmethod
    def _illegal_chars_warning(where: str, removed_chars: set[str]) -> str:
        hex_chars = ", ".join(f"0x{ord(c):x}" for c in removed_chars)
        return f"warning: removed illegal characters ({hex_chars}) from {where}"


class Performance:
    """
    Performance data (perfdata) representation.

    :term:`Performance data` are created during metric evaluation in a context
    and are written into the *perfdata* section of the plugin's output.
    :class:`Performance` allows the creation of value objects that are passed
    between other mplugin objects.

    For sake of consistency, performance data should represent their values in
    their respective base unit, so
    :python:`Performance('size', 10000, 'B')`
    is better than
    :python:`Performance('size', 10, 'kB')`.

    .. seealso::

        See the
        `Monitoring Plugin Guidelines Repository <https://github.com/monitoring-plugins/monitoring-plugin-guidelines/blob/main/monitoring_plugins_interface/03.Output.md#performance-data>`__
        or the
        `Monitoring Plugins Development Guidelines <https://www.monitoring-plugins.org/doc/guidelines.html#AEN197>`__
        for details.


    :param label: The short identifier, results in graph titles for example
       (20 chars or less recommended).
    :param value: The measured value (usually an ``int``, ``float``, or ``bool``).
    :param uom: The unit of measure -- use base units wherever possible.
    :param warn: The warning range.
    :param crit: The critical range.
    :param min: The known value minimum (``None`` for no minimum).
    :param max: The known value maximum (``None`` for no maximum).
    :raises RuntimeError: If the label contains an apostrophe or equals sign.
    """

    label: str
    """The short identifier, results in graph titles for example (20 chars or less recommended)."""

    value: typing.Any
    """The measured value (usually an ``int``, ``float``, or ``bool``)."""

    uom: str | None
    """The unit of measure -- use base units wherever possible."""

    warn: RangeSpec | None
    """The warning range."""

    crit: RangeSpec | None
    """The critical range."""

    min: float | None
    """The known value minimum (``None`` for no minimum)."""

    max: float | None
    """The known value maximum (``None`` for no maximum)."""

    def __init__(
        self,
        label: str,
        value: typing.Any,
        uom: str | None = None,
        warn: RangeSpec | None = None,
        crit: RangeSpec | None = None,
        min: float | None = None,
        max: float | None = None,
    ) -> None:
        """Create new performance data object."""
        if "'" in label or "=" in label:
            raise RuntimeError("label contains illegal characters", label)
        self.label = label
        self.value = value
        self.uom = uom
        self.warn = warn
        self.crit = crit
        self.min = min
        self.max = max

    @staticmethod
    def _quote(label: str) -> str:
        if re.match(r"^\w+$", label):
            return label
        return f"'{label}'"

    def __str__(self) -> str:
        """String representation conforming to the plugin API.

        Labels containing spaces or special characters will be quoted.
        """

        performance: str = f"{Performance._quote(self.label)}={self.value}"

        if self.uom is not None:
            performance += self.uom

        out: list[str] = [performance]

        # https://www.monitoring-plugins.org/doc/guidelines.html#AEN197
        # warn, crit, min or max may be null (for example, if the threshold is not defined or min and max do not apply). Trailing unfilled semicolons can be dropped

        if self.warn is None:
            out.append("")
        else:
            out.append(str(self.warn))

        if self.crit is None:
            out.append("")
        else:
            out.append(str(self.crit))

        if self.min is None:
            out.append("")
        else:
            out.append(str(self.min))

        if self.max is None:
            out.append("")
        else:
            out.append(str(self.max))

        return re.sub(r";+$", "", ";".join(out))


P = typing.ParamSpec("P")


R = typing.TypeVar("R")


def guarded(
    original_function: typing.Any = None, verbose: typing.Any = None
) -> typing.Any:
    """Run a function in mplugin's runtime environment.

    `guarded` makes the decorated function behave correctly with respect
    to the monitoring plugin API if it aborts with an uncaught exception or
    a timeout. It exits with an *unknown* exit code and prints a
    traceback in a format acceptable by monitoring solution.

    This function should be used as a decorator for the script's `main`
    function.

    :param verbose: Optional keyword parameter to control verbosity
        level during early execution (before
        :meth:`Check.main` has been called). For example,
        use ``@guarded(verbose=0)`` to turn tracebacks in that phase off.
    """

    def _decorate(func: typing.Callable[P, R]):
        @functools.wraps(func)
        def wrapper(*args: typing.Any, **kwds: typing.Any):
            runtime = _Runtime()
            if verbose is not None:
                runtime.verbose = verbose
            try:
                return func(*args, **kwds)
            except Timeout as exc:
                runtime._handle_exception(  # type: ignore
                    f"Timeout: check execution aborted after {exc}"
                )
            except Exception:  # noqa: BLE001
                runtime._handle_exception()  # type: ignore

        return wrapper

    if original_function is not None:
        assert callable(original_function), (
            f'Function {original_function!r} not callable. Forgot to add "verbose=" keyword?'
        )
        return _decorate(original_function)
    return _decorate  # type: ignore


class _Runtime:
    """Functions and classes to interface with the system.

    This module contains the :class:`Runtime` class that handles exceptions,
    timeouts and logging. Plugin authors should not use Runtime directly,
    but decorate the plugin's main function with :func:`~.runtime.guarded`.
    """

    instance: _Runtime | None = None  # type: ignore
    check: Check | None = None
    _verbose = 1
    _colorize: bool = False
    """Use ANSI colors to colorize the logging output"""
    timeout: int | None = None
    logchan: logging.StreamHandler[io.StringIO]
    output: _Output
    stdout: io.StringIO | None = None
    exitcode: int = 70  # EX_SOFTWARE

    def __new__(cls) -> _Runtime:  # noqa: PYI034
        if not cls.instance:
            cls.instance: _Runtime = super().__new__(cls)
        return cls.instance

    def __init__(self) -> None:
        rootlogger = logging.getLogger("mplugin")
        rootlogger.setLevel(logging.DEBUG)
        self.logchan = logging.StreamHandler(io.StringIO())
        self.logchan.setFormatter(logging.Formatter("%(message)s"))
        rootlogger.addHandler(self.logchan)
        self.output = _Output(self.logchan)

    def _handle_exception(self, statusline: str | None = None) -> typing.NoReturn:
        exc_type, value = sys.exc_info()[0:2]
        name = self.check.name.upper() + " " if self.check else ""
        self.output.status = f"{name}UNKNOWN: {statusline or traceback.format_exception_only(exc_type, value)[0].strip()}"
        if self.verbose > 0:
            self.output.add_longoutput(traceback.format_exc())
        print(f"{self.output}", end="", file=self.stdout)
        self.exitcode = 3
        self.sysexit()

    @property
    def verbose(self) -> int:
        return self._verbose

    @verbose.setter
    def verbose(self, verbose: typing.Any) -> None:
        if isinstance(verbose, int):
            self._verbose = verbose
        elif isinstance(verbose, float):
            self._verbose = int(verbose)
        else:
            self._verbose = len(verbose or [])
        if self._verbose >= 3:
            self.logchan.setLevel(logging.DEBUG)
            self._verbose = 3
        elif self._verbose == 2:
            self.logchan.setLevel(logging.INFO)
        else:
            self.logchan.setLevel(logging.WARNING)
        self.output.verbose = self._verbose

    @property
    def colorize(self) -> int:
        return self._colorize

    @colorize.setter
    def colorize(self, colorize: bool) -> None:
        self._colorize = colorize
        if colorize:
            self.logchan.setFormatter(self._AnsiColorFormatter("%(message)s"))
        else:
            self.logchan.setFormatter(logging.Formatter("%(message)s"))

    def run(self, check: Check) -> None:
        check()
        self.output.add(check)
        self.exitcode = check.exitcode

    @staticmethod
    def _with_timeout(
        time: int, func: typing.Callable[P, R], *args: typing.Any, **kwargs: typing.Any
    ) -> None:
        """Call `func` but terminate after `t` seconds."""

        if os.name == "posix":
            signal = importlib.import_module("signal")

            def timeout_handler(signum: int, frame: typing.Any) -> typing.NoReturn:
                raise Timeout(f"{time}s")

            signal.signal(signal.SIGALRM, timeout_handler)
            signal.alarm(time)
            try:
                func(*args, **kwargs)
            finally:
                signal.alarm(0)

        if os.name == "nt":
            # We use a thread here since NT systems don't have POSIX signals.
            threading = importlib.import_module("threading")

            func_thread = threading.Thread(target=func, args=args, kwargs=kwargs)
            func_thread.daemon = True  # quit interpreter even if still running
            func_thread.start()
            func_thread.join(time)
            if func_thread.is_alive():
                raise Timeout(f"{time}s")

    def execute(
        self,
        check: Check,
        verbose: typing.Any = None,
        timeout: typing.Any = None,
        colorize: bool = False,
    ) -> typing.NoReturn:
        self.check = check
        if verbose is not None:
            self.verbose = verbose
        if timeout is not None:
            self.timeout = int(timeout)
        if colorize:
            self.colorize = True
        if self.timeout:
            _Runtime._with_timeout(self.timeout, self.run, check)
        else:
            self.run(check)
        print(f"{self.output}", end="", file=self.stdout)
        self.sysexit()

    def sysexit(self) -> typing.NoReturn:
        sys.exit(self.exitcode)

    class _AnsiColorFormatter(logging.Formatter):
        """https://medium.com/@kamilmatejuk/inside-python-colorful-logging-ad3a74442cc6"""

        def format(self, record: logging.LogRecord) -> str:
            no_style = "\033[0m"
            bold = "\033[91m"
            grey = "\033[90m"
            yellow = "\033[93m"
            red = "\033[31m"
            red_light = "\033[91m"
            blue = "\033[34m"
            start_style = {
                "DEBUG": grey,
                "INFO": blue,
                "WARNING": yellow,
                "ERROR": red,
                "CRITICAL": red_light + bold,
            }.get(record.levelname, no_style)
            end_style = no_style
            return f"{start_style}{super().format(record)}{end_style}"


class Metric:
    """Single measured value. Structured representation for data points.

    Instances of this class are passed as value objects between most of
    mplugin's core classes. Typically, :class:`~.Resource` objects
    emit a list of metrics as result of their :meth:`~.Resource.probe`
    methods.

    The value should be expressed in terms of base units, so
    :python:`Metric('swap', 10240, 'B')`
    is better than
    :python:`Metric('swap', 10, 'kiB')`.


    :param name: A short internal identifier for the value -- appears
        also in the performance data.
    :param value: A data point. This value usually has a boolean or numeric type,
        but other types are also possible.
    :param uom: :term:`unit of measure`, preferably as ISO
        abbreviation like ``s``.
    :param min: The minimum value or ``None`` if there is no known minimum.
    :param max: The maximum value or ``None`` if there is no known maximum.
    :param context: A :class:`Context` or its name. Defaults to the metric's
        name if omitted.
    :param resource: The :class:`Resource` that produced the metric, if known.
    """

    name: str
    """A short internal identifier for the value -- appears also in the
    performance data."""

    value: typing.Any
    """A data point. This value usually has a boolean or numeric type,
    but other types are also possible."""

    uom: str | None = None
    """:term:`unit of measure`, preferably as ISO
        abbreviation like ``s``."""

    min: float | None = None
    """The minimum value or ``None`` if there is no known minimum."""

    max: float | None = None
    """The maximum value or ``None`` if there is no known maximum."""

    context_name: str
    """The name of the associated :class:`~.Context` (defaults to the
        metric’s name if left out)."""

    __context: Context | None = None
    __resource: Resource | None = None

    # Changing these now would be API-breaking, so we'll ignore these
    # shadowed built-ins
    # pylint: disable-next=redefined-builtin
    def __init__(
        self,
        name: str,
        value: typing.Any,
        uom: str | None = None,
        min: float | None = None,
        max: float | None = None,
        context: str | Context | None = None,
        resource: Resource | None = None,
    ) -> None:
        """Creates new Metric instance."""
        self.name = name
        self.value = value
        self.uom = uom
        self.min = min
        self.max = max
        if context is not None:
            if isinstance(context, str):
                self.context_name = context
            if isinstance(context, Context):
                self.context_name = context.name
                self.__context = context
        else:
            self.context_name = name
        if resource is not None:
            self.__resource = resource

    def __str__(self) -> str:
        """Same as :attr:`valueunit`."""
        return self.valueunit

    @property
    def resource(self) -> Resource:
        """Associated resource.

        :raises RuntimeError: If no resource has been associated.
        """
        if not self.__resource:
            raise RuntimeError("no resource set for metric", self.name)
        return self.__resource

    @resource.setter
    def resource(self, resource: Resource) -> None:
        self.__resource = resource

    @property
    def context(self) -> Context:
        """Associated context.

        A context name alone does not associate an instance; the check resolves
        it during evaluation.

        :raises RuntimeError: If no context has been associated.
        """
        if not self.__context:
            raise RuntimeError("no context set for metric", self.name)
        return self.__context

    @context.setter
    def context(self, context: Context) -> None:
        self.__context = context

    @property
    def description(self) -> str | None:
        """Human-readable, detailed string representation.

        Delegates to the associated :class:`Context` to format the value.

        :returns: :meth:`Context.describe` output or
            :attr:`valueunit` if no context has been associated yet
        """
        if self.__context:
            return self.__context.describe(self)
        return str(self)

    @property
    def valueunit(self) -> str:
        """Compact string representation.

        This is just the value and the unit. If the value is a real
        number, express the value with a limited number of digits to
        improve readability.
        """
        return "{}{}".format(self._human_readable_value, self.uom or "")

    @property
    def _human_readable_value(self) -> str:
        """Limit number of digits for floats."""
        if isinstance(self.value, numbers.Real) and not isinstance(
            self.value, numbers.Integral
        ):
            return f"{self.value:.4g}"
        return str(self.value)

    def evaluate(self) -> Result | ServiceState:
        """Evaluates this instance according to the context.

        :return: A :class:`Result` or :class:`ServiceState`.
        :raises RuntimeError: If no context or resource has been associated.
        """
        return self.context.evaluate(self, self.resource)

    def performance(self) -> list[Performance]:
        """Generates performance data according to the context.

        :return: A list of :class:`Performance` objects, possibly empty.
        :raises RuntimeError: If no context or resource has been associated.
        """
        result = self.context.performance(self, self.resource)

        if result is None:
            return []

        if isinstance(result, Performance):
            return [result]

        return list(result)


class Resource:
    """Abstract base class for custom domain models.

    Domain model for data :term:`acquisition`.

    :class:`Resource` is the base class for the plugin's :term:`domain
    model`. It should model the relevant details of reality that a plugin is
    supposed to check. The :class:`Check` controller calls
    :meth:`Resource.probe` on all passed resource objects to acquire data.

    Plugin authors should subclass :class:`Resource` and write
    whatever methods are needed to get the interesting bits of information.
    The most important resource subclass should be named after the plugin
    itself.

    Subclasses may add arguments to the constructor to parametrize
    information retrieval.
    """

    @property
    def name(self) -> str:
        """The resource's class name, used as the default check name."""
        return self.__class__.__name__

    def probe(
        self,
    ) -> list[Metric] | Metric | typing.Generator[Metric, None, None]:
        """Query system state and return metrics.

        This is the only method called by the check controller.
        It should trigger all necessary actions and create metrics.

        A plugin can perform several measurements at once.

        .. code-block:: Python

            def probe(self):
                self.users = self.list_users()
                self.unique_users = set(self.users)
                return [
                    Metric("total", len(self.users), min=0, context="users"),
                    Metric("unique", len(self.unique_users), min=0, context="users"),
                ]

        Alternatively, the probe() method can act as generator and yield metrics:

        .. code-block:: Python

            def probe(self):
                self.users = self.list_users()
                self.unique_users = set(self.users)
                yield Metric('total', len(self.users), min=0,
                                        context='users')
                yield Metric('unique', len(self.unique_users), min=0,
                                        context='users')

        :return: list of :class:`~mplugin.Metric` objects,
            or generator that emits :class:`~mplugin.Metric`
            objects, or single :class:`~mplugin.Metric`
            object
        """
        return []


class Result:
    """Evaluation outcome consisting of state and explanation.

    A Result object is typically emitted by a
    :class:`~mplugin.Context` object and represents the
    outcome of an evaluation. It contains a
    :class:`ServiceState` as well as an explanation.
    Plugin authors may subclass Result to implement specific features.

    Outcomes from evaluating metrics in contexts.

    The :class:`Result` class is the base class for all evaluation results.
    The :class:`Results` class (plural form) provides a result container with
    access functions and iterators.

    Plugin authors may create their own :class:`Result` subclass to
    accommodate special needs.

    :param state: State produced by the evaluation.
    :param hint: Optional explanation appended to the metric description.
    :param metric: Optional metric that produced this result.
    """

    state: ServiceState

    hint: str | None

    metric: Metric | None

    def __init__(
        self,
        state: ServiceState,
        hint: str | None = None,
        metric: Metric | None = None,
    ) -> None:
        self.state = state
        self.hint = hint
        self.metric = metric

    def __str__(self) -> str:
        """Textual result explanation.

        The result explanation is taken from :attr:`metric.description`
        (if a metric has been passed to the constructor), followed
        optionally by the value of :attr:`hint`. This method's output
        should consist only of a text for the reason but not for the
        result's state. The latter is rendered independently.

        :returns: result explanation or empty string
        """
        if self.metric and self.metric.description:
            desc = self.metric.description
        else:
            desc = None

        if self.hint and desc:
            return f"{desc} ({self.hint})"
        if self.hint:
            return self.hint
        if desc:
            return desc
        return ""

    @property
    def resource(self) -> Resource | None:
        """Resource of the metric, or ``None`` if there is no metric.

        :raises RuntimeError: If the metric has no associated resource.
        """
        if not self.metric:
            return None
        return self.metric.resource

    @property
    def context(self) -> Context | None:
        """Context of the metric, or ``None`` if there is no metric.

        :raises RuntimeError: If the metric has no associated context.
        """
        if not self.metric:
            return None
        return self.metric.context

    def __eq__(self, value: object) -> bool:
        if not isinstance(value, Result):
            return False
        return (
            self.state == value.state
            and self.hint == value.hint
            and self.metric == value.metric
        )


class Results:
    """Container for result sets.

    Basically, this class manages a set of results and provides
    convenient access methods by index, name, or result state. It is
    meant to make queries in :class:`~.summary.Summary`
    implementations compact and readable.

    The constructor accepts an arbitrary number of result objects and
    adds them to the container.
    """

    results: list[Result]
    by_state: dict[ServiceState, list[Result]]
    by_name: dict[str, Result]

    def __init__(self, *results: Result) -> None:
        self.results = []
        self.by_state = collections.defaultdict(list)
        self.by_name = {}
        if results:
            self.add(*results)

    def add(self, *results: Result) -> Results:
        """Adds more results to the container.

        Besides passing :class:`Result` objects in the constructor,
        additional results may be added after creating the container.

        Named results are indexed by metric name; adding another result with
        the same name replaces that name's lookup while retaining both results.

        :returns: This container.
        :raises ValueError: if a value is not a :class:`Result` object
        """
        for result in results:
            if not isinstance(result, Result):  # type: ignore
                raise ValueError(  # noqa: TRY004
                    "trying to add non-Result to Results container", result
                )
            self.results.append(result)
            self.by_state[result.state].append(result)
            try:
                self.by_name[result.metric.name] = result  # type: ignore
            except AttributeError:
                pass
        return self

    def __iter__(self) -> typing.Generator[Result, typing.Any, None]:
        """Iterates over all results.

        The iterator is sorted in order of decreasing state
        significance (unknown > critical > warning > ok).

        :returns: result object iterator
        """
        for state in sorted(self.by_state, reverse=True):
            yield from self.by_state[state]

    def __len__(self) -> int:
        """Number of results in this container."""
        return len(self.results)

    def __getitem__(self, item: int | str) -> Result:
        """Access result by index or name.

        If *item* is an integer, the itemth element in the
        container is returned. If *item* is a string, it is used to
        look up the most recently added result with that metric name. Integer
        indices use insertion order, unlike iteration by state significance.

        :raises KeyError: if no matching name is found
        :raises IndexError: if an integer index is out of range
        """
        if isinstance(item, int):
            return self.results[item]
        return self.by_name[item]

    def __contains__(self, name: str) -> bool:
        """Tests if a result with given name is present.

        :returns: boolean
        """
        return name in self.by_name

    @property
    def most_significant_state(self) -> ServiceState:
        """The "worst" state found in all results.

        :returns: :obj:`~mplugin.state.ServiceState` object
        :raises ValueError: if no results are present
        """
        return max(self.by_state.keys())

    @property
    def most_significant(self) -> list[Result]:
        """Returns list of results with most significant state.

        From all results present, a subset with the "worst" state is
        selected.

        :returns: list of :class:`Result` objects or empty list if no
            results are present
        """
        try:
            return self.by_state[self.most_significant_state]
        except ValueError:
            return []

    @property
    def first_significant(self) -> Result:
        """Selects one of the results with most significant state.

        :returns: :class:`Result` object
        :raises IndexError: if no results are present
        """
        return self.most_significant[0]


class Summary:
    """Creates a summary formatter object.

    Create status line from results.

    This module contains the :class:`Summary` class which serves as base
    class to get a status line from the check's :class:`~.result.Results`. A
    Summary object is used by :class:`~.check.Check` to obtain a suitable data
    :term:`presentation` depending on the check's overall state.

    Plugin authors may either stick to the default implementation or subclass it
    to adapt it to the check's domain. The status line is probably the most
    important piece of text returned from a check: It must lead directly to the
    problem in the most concise way. So while the default implementation is quite
    usable, plugin authors should consider subclassing to provide a specific
    implementation that gets the output to the point.

    This base class takes no parameters in its constructor, but subclasses may
    provide more elaborate constructors that accept parameters to influence
    output creation.
    """

    def ok(self, results: Results) -> str:
        """Formats status line when overall state is ok.

        The default implementation returns a string representation of
        the first result.

        :param results: :class:`~mplugin.Results` container
        :returns: status line
        """
        return f"{results[0]}"

    def problem(self, results: Results) -> str:
        """Formats status line when overall state is not ok.

        The default implementation returns a string representation of the
        first significant result, i.e. the result with the "worst"
        state.

        :param results: :class:`~.result.Results` container
        :returns: status line
        """
        return f"{results.first_significant}"

    def verbose(self, results: Results) -> str | list[str] | tuple[str, ...]:
        """Provides extra lines if verbose plugin execution is requested.

        The default implementation returns a line for each result in a
        non-ok state, ordered by decreasing state significance.

        :param results: :class:`~.result.Results` container
        :returns: list of strings
        """
        msgs: list[str] = []
        for result in results:
            if result.state == ok:
                continue
            msgs.append(f"{result.state}: {result}")
        return msgs

    def empty(self) -> typing.Literal["no check results"]:
        """Formats status line when the result set is empty.

        :returns: status line
        """
        return "no check results"


FmtMetric = str | typing.Callable[["Metric", "Context"], str]


class Context:
    """Creates generic context identified by `name`.

    Metadata about metrics to perform data :term:`evaluation`.

    This module contains the :class:`Context` class, which is the base for
    all contexts. :class:`ScalarContext` is an important specialization to
    cover numeric contexts with warning and critical thresholds. The
    :class:`Check` controller selects a context for each :class:`Metric` by
    matching the metric's :attr:`~Metric.context_name` with the context's
    :attr:`name`. The same context may be used for several metrics.

    Plugin authors can use :class:`ScalarContext` for common scalar checks,
    or subclass :class:`Context` for custom evaluation or performance data.

    Generic contexts just format associated metrics and evaluate
    always to :obj:`~mplugin.ok`. Metric formatting is
    controlled with the :attr:`fmt_metric` attribute. It can either
    be a string or a callable. See the :meth:`describe` method for
    how formatting is done.

    :param name: A context name matched by :attr:`Metric.context_name`.
    :param fmt_metric: string or callable to convert
        context and associated metric to a human readable string
    """

    name: str
    fmt_metric: FmtMetric | None

    def __init__(
        self,
        name: str,
        fmt_metric: FmtMetric | None = None,
    ) -> None:

        self.name = name
        self.fmt_metric = fmt_metric

    def evaluate(self, metric: Metric, resource: Resource) -> Result | ServiceState:
        """Determines state of a given metric.

        This base implementation returns a :class:`Result` with state :obj:`ok`
        in all cases. Plugin authors may override this method in
        subclasses to specialize behaviour.

        :param metric: associated metric that is to be evaluated
        :param resource: resource that produced the associated metric
            (may optionally be consulted)
        :returns: :class:`~.result.Result` or
            :class:`~.state.ServiceState` object
        """
        return self.result(ok, metric=metric)

    def result(
        self,
        state: ServiceState,
        hint: str | None = None,
        metric: Metric | None = None,
    ) -> Result:
        """
        Create a Result object with the given state, hint, and metric.

        :param state: The service state for the result.
        :param hint: An optional hint message providing additional context.
        :param metric: An optional Metric object associated with the result.

        :return: A Result object containing the provided state, hint, and metric.
        """
        return Result(state=state, hint=hint, metric=metric)

    def ok(
        self,
        hint: str | None = None,
        metric: Metric | None = None,
    ) -> Result:
        """
        Create a successful Result.

        :param hint: Optional hint message providing additional context about the successful operation.
        :param metric: Optional Metric object associated with this result.

        :return: A Result object representing a successful operation.
        """
        return self.result(ok, hint=hint, metric=metric)

    def warning(
        self,
        hint: str | None = None,
        metric: Metric | None = None,
    ) -> Result:
        """
        Create a warning result.

        :param hint: Optional hint message to provide additional context for the warning.
        :param metric: Optional metric associated with the warning.

        :return: A Result object representing a warning.
        """
        return self.result(warning, hint=hint, metric=metric)

    def critical(
        self,
        hint: str | None = None,
        metric: Metric | None = None,
    ) -> Result:
        """
        Create a critical result.

        :param hint: Optional hint message providing additional context about the critical result.
        :param metric: Optional metric object associated with this critical result.

        :return: A Result object representing a critical state.
        """
        return self.result(critical, hint=hint, metric=metric)

    def unknown(
        self,
        hint: str | None = None,
        metric: Metric | None = None,
    ) -> Result:
        """
        Create a Result object with an unknown status.

        :param hint: Optional hint message providing additional context about why the result is unknown
        :param metric: Optional Metric object associated with this result

        :return: A Result object with unknown status
        """
        return self.result(unknown, hint=hint, metric=metric)

    def performance(
        self, metric: Metric, resource: Resource
    ) -> (
        Performance
        | typing.Sequence[Performance]
        | typing.Generator[Performance, typing.Any, None]
        | None
    ):
        """Derives performance data from a given metric.

        This base implementation just returns none. Plugin authors may
        override this method in subclass to specialize behaviour.

        .. code-block:: python

            def performance(self, metric: Metric, resource: Resource) -> Performance:
                return Performance(label=metric.name, value=metric.value)

        .. code-block:: python

            def performance(
                self, metric: Metric, resource: Resource
            ) -> Performance | None:
                if not opts.performance_data:
                    return None
                return Performance(
                    metric.name,
                    metric.value,
                    metric.uom,
                    self.warning,
                    self.critical,
                    metric.min,
                    metric.max,
                )

        :param metric: associated metric from which performance data are
            derived
        :param resource: resource that produced the associated metric
            (may optionally be consulted)
        :returns: A :class:`Performance`, a sequence or generator of
            performance data, or ``None``.
        """
        return None

    def describe(self, metric: Metric) -> str | None:
        """Provides human-readable metric description.

        Formats the metric according to the :attr:`fmt_metric`
        attribute. If :attr:`fmt_metric` is a string, it is evaluated as
        format string with ``name``, ``value``, ``uom``, ``valueunit``,
        ``min`` and ``max`` in the root namespace.
        If :attr:`fmt_metric` is callable, it is called with the metric
        and this context as arguments. If :attr:`fmt_metric` is not set,
        this default implementation does not return a description.

        Plugin authors may override this method in subclasses to control
        text output more tightly.

        :param metric: associated metric
        :returns: description string or None
        """
        if not self.fmt_metric:
            return None

        if isinstance(self.fmt_metric, str):
            return self.fmt_metric.format(
                name=metric.name,
                value=metric.value,
                uom=metric.uom,
                valueunit=metric.valueunit,
                min=metric.min,
                max=metric.max,
            )

        return self.fmt_metric(metric, self)


class ScalarContext(Context):
    """Evaluate scalar metrics against warning and critical ranges.

    :param name: Name used to associate metrics with this context.
    :param warning: Warning threshold as a :class:`Range`, range string or
        number; ``None`` accepts values from zero to positive infinity.
    :param critical: Critical threshold in the same form as *warning*.
    :param fmt_metric: String or callable used to describe a metric.
    """

    warn_range: Range
    """The range of values that do not trigger a warning."""

    critical_range: Range
    """The range of values that do not trigger a critical result."""

    def __init__(
        self,
        name: str,
        warning: RangeSpec | None = None,
        critical: RangeSpec | None = None,
        fmt_metric: FmtMetric = "{name} is {valueunit}",
    ) -> None:
        """Create a scalar context."""
        super().__init__(name, fmt_metric)
        self.warn_range = Range(warning)
        self.critical_range = Range(critical)

    def evaluate(self, metric: Metric, resource: Resource) -> Result:
        """Compares metric with ranges and determines result state.

        The critical range is checked first, followed by the warning range.
        A value that matches neither range therefore produces a critical
        result. Plugin authors may override this method in subclasses to
        provide custom evaluation logic.

        :param metric: metric that is to be evaluated
        :param resource: not used
        :returns: :class:`~mplugin.Result` object
        """
        if not self.critical_range.match(metric.value):
            return self.critical(self.critical_range.violation, metric)
        if not self.warn_range.match(metric.value):
            return self.warning(self.warn_range.violation, metric)
        return self.ok(None, metric)

    def performance(self, metric: Metric, resource: Resource) -> Performance:
        """Derives performance data.

        The metric's attributes are combined with the local
        :attr:`warn_range` and :attr:`critical_range` ranges to get a
        fully populated :class:`Performance`
        object.

        :param metric: metric from which performance data are derived
        :param resource: not used
        :returns: :class:`Performance` object
        """
        return Performance(
            metric.name,
            metric.value,
            metric.uom,
            self.warn_range,
            self.critical_range,
            metric.min,
            metric.max,
        )


class _Contexts:
    """Container for collecting all generated contexts."""

    by_name: dict[str, Context]

    def __init__(self) -> None:
        self.by_name = {
            "default": ScalarContext("default", "", ""),
            "null": Context("null"),
        }

    def add(self, context: Context) -> None:
        self.by_name[context.name] = context

    def __getitem__(self, context_name: str) -> Context:
        try:
            return self.by_name[context_name]
        except KeyError:
            raise KeyError(
                "cannot find context",
                context_name,
                "known contexts: {}".format(", ".join(self.by_name.keys())),
            )

    def __contains__(self, context_name: str) -> bool:
        return context_name in self.by_name

    def __iter__(self) -> typing.Iterator[str]:
        return iter(self.by_name)


log: logging.Logger = logging.getLogger("mplugin")


class Check:
    """Controller logic for check execution.

    The class :class:`Check` orchestrates the various stages of check
    execution. The runtime handles output, timeouts and process exit.

    When a check is called (using :meth:`Check.main` or
    :meth:`Check.__call__`), it probes all resources and evaluates the
    returned metrics to results and performance data. A typical usage
    pattern would be to populate a check with domain objects and then
    delegate control to it.

    :param objects: Resources, contexts, a summary or results to add.
    :param name: Output prefix. If omitted or empty, adding a resource sets
        the prefix to the first resource's name.
    """

    resources: list[Resource]
    contexts: _Contexts
    _summary: Summary
    results: Results
    perfdata: list[str]
    name: str

    def __init__(
        self,
        *objects: Resource | Context | Summary | Results,
        name: str | None = None,
    ) -> None:
        """Creates and configures a check.

        Specialized *objects* representing resources, contexts,
        summary, or results are passed to the :meth:`add` method.
        Alternatively, objects can be added later manually.
        If no *name* is given, the output prefix is set to the first
        resource's name. If no resource is added, the prefix remains empty.
        """
        self.resources = []
        self.contexts = _Contexts()
        self._summary = Summary()
        self.results = Results()
        self.perfdata = []
        if name is not None:
            self.name = name
        else:
            self.name = ""
        self.add(*objects)

    def add(self, *objects: Resource | Context | Summary | Results):
        """Adds domain objects to a check.

        :param objects: one or more objects that are descendants from
            :class:`~mplugin.Resource`,
            :class:`~mplugin.Context`,
            :class:`~mplugin.Summary`, or
            :class:`~mplugin.Results`.
        :returns: This check.
        :raises TypeError: If an object has an unsupported type.
        """
        for obj in objects:
            if isinstance(obj, Resource):
                self.resources.append(obj)
                if self.name is None:  # type: ignore
                    self.name = ""
                elif self.name == "":
                    self.name = self.resources[0].name
            elif isinstance(obj, Context):
                self.contexts.add(obj)
            elif isinstance(obj, Summary):
                self._summary = obj
            elif isinstance(obj, Results):  # type: ignore
                self.results = obj
            else:
                raise TypeError(f"cannot add type {type(obj)} to check", obj)
        return self

    def _evaluate_resource(self, resource: Resource) -> None:
        metric = None
        try:
            metrics = resource.probe()
            if not metrics:
                log.warning("resource %s did not produce any metric", resource.name)
            if isinstance(metrics, Metric):
                # resource returned a bare metric instead of list/generator
                metrics = [metrics]
            for metric in metrics:
                context = self.contexts[metric.context_name]
                metric.context = context
                metric.resource = resource

                result = metric.evaluate()

                if isinstance(result, Result):
                    self.results.add(result)
                elif isinstance(result, ServiceState):  # type: ignore
                    self.results.add(Result(result, metric=metric))
                else:
                    raise ValueError(  # noqa: TRY004
                        "evaluate() returned neither Result nor ServiceState object",
                        metric.name,
                        result,
                    )
                for performance in metric.performance():
                    self.perfdata.append(str(performance))
        except CheckError as e:
            self.results.add(Result(unknown, str(e), metric))

    def __call__(self) -> None:
        """Actually run the check.

        After a check has been called, the :attr:`results` and
        :attr:`perfdata` attributes are populated with the outcomes. In
        most cases, you should not use __call__ directly but invoke
        :meth:`main`, which delegates check execution to the
        :class:`Runtime` environment.
        """
        for resource in self.resources:
            self._evaluate_resource(resource)
        self.perfdata = sorted([p for p in self.perfdata if p])

    def main(
        self,
        verbose: typing.Any = None,
        timeout: typing.Any = None,
        colorize: bool = False,
    ) -> typing.NoReturn:
        """All-in-one control delegation to the runtime environment.

        Run the check (via :meth:`__call__`), print results and exit the
        program with the corresponding status code. Decorate the caller with
        :func:`guarded` to report uncaught exceptions and timeouts as unknown.

        :param verbose: output verbosity level between 0 and 3
        :param timeout: abort check execution with a :exc:`Timeout`
            exception after so many seconds (use 0 for no timeout)
        :param colorize: Use ANSI colors to colorize the logging output
        """
        runtime = _Runtime()
        runtime.execute(self, verbose=verbose, timeout=timeout, colorize=colorize)

    @property
    def state(self) -> ServiceState:
        """Overall check state.

        The most significant (=worst) state seen in :attr:`results` so
        far. :obj:`unknown` if no results have been
        collected yet. Corresponds with :attr:`~Check.exitcode`. Read-only
        property.
        """
        try:
            return self.results.most_significant_state
        except ValueError:
            return unknown

    @property
    def summary(self) -> str:
        """Status line summary string.

        The first line of output that summarizes the situation as
        perceived by the check. The string is usually queried from a
        :class:`Summary` object. Read-only property.
        """
        if not self.results:
            return self._summary.empty() or ""

        if self.state == ok:
            return self._summary.ok(self.results) or ""

        return self._summary.problem(self.results) or ""

    @property
    def verbose(self) -> str | list[str] | tuple[str, ...]:
        """Additional lines of output.

        Long text output if check runs in verbose mode. Also queried
        from :class:`Summary`. Read-only property.
        """
        return self._summary.verbose(self.results) or ""

    @property
    def exitcode(self) -> int:
        """Overall check exit code according to the monitoring API.

        Corresponds with :py:attr:`~Check.state`. Read-only property.
        """
        try:
            return int(self.results.most_significant_state)
        except ValueError:
            return 3


# END EMBEDDED MPLUGIN
# isort: on

is_dbus = True

try:
    # Look for gi https://gnome.pages.gitlab.gnome.org/pygobject
    from gi.repository.Gio import BusType, DBusProxy, DBusProxyFlags
except ImportError:
    # Fallback to the command line interface source.
    is_dbus = False


__version__: str = "5.0.2"

ActiveState = Literal[
    "active", "reloading", "inactive", "failed", "activating", "deactivating"
]
"""From the `D-Bus interface of systemd documentation
<https://www.freedesktop.org/software/systemd/man/org.freedesktop.systemd1.html#Properties1>`_:

``ActiveState`` contains a state value that reflects whether the unit
is currently active or not. The following states are currently defined:

* ``active``,
* ``reloading``,
* ``inactive``,
* ``failed``,
* ``activating``, and
* ``deactivating``.

``active`` indicates that unit is active (obviously...).

``reloading`` indicates that the unit is active and currently reloading
its configuration.

``inactive`` indicates that it is inactive and the previous run was
successful or no previous run has taken place yet.

``failed`` indicates that it is inactive and the previous run was not
successful (more information about the reason for this is available on
the unit type specific interfaces, for example for services in the
Result property, see below).

``activating`` indicates that the unit has previously been inactive but
is currently in the process of entering an active state.

Conversely ``deactivating`` indicates that the unit is currently in the
process of deactivation.
"""


SubState = Literal[
    "abandoned",
    "activating-done",
    "activating",
    "active",
    "auto-restart",
    "cleaning",
    "condition",
    "deactivating-sigkill",
    "deactivating-sigterm",
    "deactivating",
    "dead",
    "elapsed",
    "exited",
    "failed",
    "final-sigkill",
    "final-sigterm",
    "final-watchdog",
    "listening",
    "mounted",
    "mounting-done",
    "mounting",
    "plugged",
    "reload",
    "remounting-sigkill",
    "remounting-sigterm",
    "remounting",
    "running",
    "start-chown",
    "start-post",
    "start-pre",
    "start",
    "stop-post",
    "stop-pre-sigkill",
    "stop-pre-sigterm",
    "stop-pre",
    "stop-sigkill",
    "stop-sigterm",
    "stop-watchdog",
    "stop",
    "tentative",
    "unmounting-sigkill",
    "unmounting-sigterm",
    "unmounting",
    "waiting",
]
"""From the `D-Bus interface of systemd documentation
<https://www.freedesktop.org/software/systemd/man/org.freedesktop.systemd1.html#Properties1>`_:

``SubState`` encodes states of the same state machine that
``ActiveState`` covers, but knows more fine-grained states that are
unit-type-specific. Where ``ActiveState`` only covers six high-level
states, ``SubState`` covers possibly many more low-level
unit-type-specific states that are mapped to the six high-level states.
Note that multiple low-level states might map to the same high-level
state, but not vice versa. Not all high-level states have low-level
counterparts on all unit types.

All sub states are listed in the file `basic/unit-def.c
<https://github.com/systemd/systemd/blob/main/src/basic/unit-def.c>`_
of the systemd source code:

* automount: ``dead``, ``waiting``, ``running``, ``failed``
* device: ``dead``, ``tentative``, ``plugged``
* mount: ``dead``, ``mounting``, ``mounting-done``, ``mounted``,
    ``remounting``, ``unmounting``, ``remounting-sigterm``,
    ``remounting-sigkill``, ``unmounting-sigterm``,
    ``unmounting-sigkill``, ``failed``, ``cleaning``
* path: ``dead``, ``waiting``, ``running``, ``failed``
* scope: ``dead``, ``running``, ``abandoned``, ``stop-sigterm``,
    ``stop-sigkill``, ``failed``
* service: ``dead``, ``condition``, ``start-pre``, ``start``,
    ``start-post``, ``running``, ``exited``, ``reload``, ``stop``,
    ``stop-watchdog``, ``stop-sigterm``, ``stop-sigkill``, ``stop-post``,
    ``final-watchdog``, ``final-sigterm``, ``final-sigkill``, ``failed``,
    ``auto-restart``, ``cleaning``
* slice: ``dead``, ``active``
* socket: ``dead``, ``start-pre``, ``start-chown``, ``start-post``,
    ``listening``, ``running``, ``stop-pre``, ``stop-pre-sigterm``,
    ``stop-pre-sigkill``, ``stop-post``, ``final-sigterm``,
    ``final-sigkill``, ``failed``, ``cleaning``
* swap: ``dead``, ``activating``, ``activating-done``, ``active``,
    ``deactivating``, ``deactivating-sigterm``, ``deactivating-sigkill``,
    ``failed``, ``cleaning``
* target:``dead``, ``active``
* timer: ``dead``, ``waiting``, ``running``, ``elapsed``, ``failed``
"""


LoadState = Literal[
    "stub", "loaded", "not-found", "bad-setting", "error", "merged", "masked"
]
"""
`src/basic/unit-def.c#L95-L103 <https://github.com/systemd/systemd/blob/1f901c24530fb9b111126381a6ea101af8040e65/src/basic/unit-def.c#L95-L103>`_

From the `D-Bus interface of systemd documentation
<https://www.freedesktop.org/software/systemd/man/org.freedesktop.systemd1.html#Properties1>`_:

``LoadState`` contains a state value that reflects whether the
configuration file of this unit has been loaded. The following states
are currently defined:

* ``loaded``,
* ``error`` and
* ``masked``.

``loaded`` indicates that the configuration was successfully loaded.

``error`` indicates that the configuration failed to load, the
``LoadError`` field contains information about the cause of this
failure.

``masked`` indicates that the unit is currently masked out (i.e.
symlinked to /dev/null or suchlike).

Note that the ``LoadState`` is fully orthogonal to the ``ActiveState``
(see below) as units without valid loaded configuration might be active
(because configuration might have been reloaded at a time where a unit
was already active).
"""

UnitType = Literal[
    "service",
    "socket",
    "target",
    "device",
    "mount",
    "automount",
    "timer",
    "swap",
    "path",
    "slice",
    "scope",
]


T = TypeVar("T")
"""For UnitCache. Can not be an inner typevar because of pylance"""


class Logger:
    """A wrapper around the Python logging module with 3 debug logging levels.

    1. ``-d``: info
    2. ``-dd``: debug
    3. ``-ddd``: verbose
    """

    __logger: logging.Logger

    __BLUE = "\x1b[0;34m"
    __PURPLE = "\x1b[0;35m"
    __CYAN = "\x1b[0;36m"
    __RESET = "\x1b[0m"

    __INFO = logging.INFO
    __DEBUG = logging.DEBUG
    __VERBOSE = 5

    def __init__(self) -> None:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logging.basicConfig(handlers=[handler])
        self.__logger = logging.getLogger(__name__)

    def set_level(self, level: int) -> None:
        # NOTSET=0
        # custom level: VERBOSE=5
        # DEBUG=10
        # INFO=20
        # WARN=30
        # ERROR=40
        # CRITICAL=50
        if level == 1:
            self.__logger.setLevel(logging.INFO)
        elif level == 2:
            self.__logger.setLevel(logging.DEBUG)
        elif level > 2:
            self.__logger.setLevel(5)

    def __log(self, level: int, color: str, msg: str, *args: object) -> None:
        a: list[str] = []
        for arg in args:
            a.append(color + str(arg) + self.__RESET)
        self.__logger.log(level, msg, *a)

    def info(self, msg: str, *args: object) -> None:
        """Log on debug level ``1``: ``-d``.

        :param msg: A message format string. Note that this means that you can
            use keywords in the format string, together with a single
            dictionary argument. No ``%`` formatting operation is performed on
            ``msg`` when no args are supplied.
        :param args: The arguments which are merged into ``msg`` using the
            string formatting operator.
        """
        self.__log(self.__INFO, self.__BLUE, msg, *args)

    def debug(self, msg: str, *args: object) -> None:
        """Log on debug level ``2``: ``-dd``.

        :param msg: A message format string. Note that this means that you can
            use keywords in the format string, together with a single
            dictionary argument. No ``%`` formatting operation is performed on
            ``msg`` when no args are supplied.
        :param args: The arguments which are merged into ``msg`` using the
            string formatting operator.
        """
        self.__log(self.__DEBUG, self.__PURPLE, msg, *args)

    def verbose(self, msg: str, *args: object) -> None:
        """Log on debug level ``3``: ``-ddd``

        :param msg: A message format string. Note that this means that you can
            use keywords in the format string, together with a single
            dictionary argument. No ``%`` formatting operation is performed on
            ``msg`` when no args are supplied.
        :param args: The arguments which are merged into ``msg`` using the
            string formatting operator.
        """
        self.__log(self.__VERBOSE, self.__CYAN, msg, *args)

    def show_levels(self) -> None:
        msg = "log level %s (%s): %s"
        self.info(msg, 1, "info", "-d")
        self.debug(msg, 2, "debug", "-dd")
        self.verbose(msg, 3, "verbose", "-ddd")


logger = Logger()


class Source:
    class BaseUnit:
        name: str
        """The name of the system unit, for example ``nginx.service``. In the
        command line table of the command ``systemctl list-units`` is the
        column containing unit names titled with “UNIT”.
        """

    class Unit(BaseUnit):
        """This class bundles all state related informations of a systemd unit in a
        object. This class is inherited by the class ``DbusUnit`` and the
        attributes are overwritten by properties.
        """

        active_state: ActiveState

        sub_state: SubState

        load_state: LoadState

        @staticmethod
        def __check_active_state(state: object) -> ActiveState:
            states: tuple[ActiveState] = get_args(ActiveState)
            if state in states:
                # https://github.com/python/mypy/issues/9718
                return state  # type: ignore
            raise ValueError(f"Invalid active state: {state}")

        @staticmethod
        def __check_sub_state(state: object) -> SubState:
            states: tuple[SubState] = get_args(SubState)
            if state in states:
                return state  # type: ignore
            raise ValueError(f"Invalid sub state: {state}")

        @staticmethod
        def __check_load_state(state: object) -> LoadState:
            states: tuple[LoadState] = get_args(LoadState)
            if state in states:
                return state  # type: ignore
            raise ValueError(f"Invalid load state: {state}")

        def __init__(
            self,
            name: str,
            active_state: object | None = None,
            sub_state: object | None = None,
            load_state: object | None = None,
        ) -> None:
            self.name = name
            self.active_state = self.__check_active_state(active_state)
            self.sub_state = self.__check_sub_state(sub_state)
            self.load_state = self.__check_load_state(load_state)

            logger.debug(
                "Create unit object: name: %s, active_state: %s, sub_state: %s, load_state: %s",
                self.name,
                self.active_state,
                self.sub_state,
                self.load_state,
            )

        def convert_to_exitcode(self) -> ServiceState:
            """Convert the different systemd states into a Nagios compatible
            exit code.

            :return: A Nagios compatible exit code: 0, 1, 2, 3
            """
            if opts.expected_state and opts.expected_state.lower() != self.active_state:
                return critical
            if self.load_state == "error" or self.active_state == "failed":
                return critical
            return ok

    @dataclass
    class Timer(BaseUnit):
        """
        # Dbus doc
        # readonly t NextElapseUSecRealtime = ...;
        # readonly t NextElapseUSecMonotonic = ...;
        # readonly t LastTriggerUSec = ...;
        # readonly t LastTriggerUSecMonotonic = ...;
        # NextElapseUSecRealtime contains the next elapsation point on the CLOCK_REALTIME clock in miscroseconds since the epoch, or 0 if this timer event does not include at least one calendar event.

        # Similarly, NextElapseUSecMonotonic contains the next elapsation point on the CLOCK_MONOTONIC clock in microseconds since the epoch, or 0 if this timer event does not include at least one monotonic event.

        # https://github.com/systemd/systemd/blob/e0270bab43a4c37028ee32ae853037df22999767/src/systemctl/systemctl-list-units.c#L668-L671'
        # TABLE_TIMESTAMP, t->next_elapse,
        # TABLE_TIMESTAMP_LEFT, t->next_elapse,
        # TABLE_TIMESTAMP, t->last_trigger.realtime,
        # TABLE_TIMESTAMP_RELATIVE_MONOTONIC, t->last_trigger.monotonic,


        # https://github.com/systemd/systemd/blob/e0270bab43a4c37028ee32ae853037df22999767/src/core/dbus-timer.c#L111
        # SD_BUS_PROPERTY("NextElapseUSecRealtime", "t", bus_property_get_usec, offsetof(Timer, next_elapse_realtime), SD_BUS_VTABLE_PROPERTY_EMITS_CHANGE),
        # SD_BUS_PROPERTY("NextElapseUSecMonotonic", "t", property_get_next_elapse_monotonic, 0, SD_BUS_VTABLE_PROPERTY_EMITS_CHANGE),
        # BUS_PROPERTY_DUAL_TIMESTAMP("LastTriggerUSec", offsetof(Timer, last_trigger), SD_BUS_VTABLE_PROPERTY_EMITS_CHANGE),
        """

        name: str
        last: int | None
        """Timestamp"""

        next: int | None
        """Timestamp"""

    class NameFilter:
        """This class stores all system unit names (e. g. ``nginx.service`` or
        ``fstrim.timer``) and provides a interface to filter the names by regular
        expressions."""

        __unit_names: set[str]

        def __init__(self, unit_names: Sequence[str] = ()) -> None:
            self.__unit_names = set(unit_names)

        def __iter__(self) -> Iterator[str]:
            yield from sorted(self.__unit_names)

        @staticmethod
        def match(unit_name: str, regexes: str | Sequence[str]) -> bool:
            """
            Match multiple regular expressions against a unit name.

            :param unit_name: The unit name to be matched.

            :param regexes: A single regular expression (``include='.*service'``) or a
                list of regular expressions (``include=('.*service', '.*mount')``).

            :return: True if one regular expression matches"""
            if isinstance(regexes, str):
                regexes = [regexes]
            for regex in regexes:
                try:
                    if re.match(regex, unit_name):
                        return True
                except re.error:
                    raise CheckSystemdRegexpError(
                        f"Invalid regular expression: '{regex}'"
                    )
            return False

        def add(self, unit_name: str) -> None:
            """Add one unit name.

            :param unit_name: The name of the unit, for example ``apt.timer``.
            """
            self.__unit_names.add(unit_name)

        def get(self) -> set[str]:
            """Get all stored unit names."""
            return self.__unit_names

        def filter(
            self,
            include: str | Sequence[str] | None = None,
            exclude: str | Sequence[str] | None = None,
        ) -> Generator[str, None, None]:
            """
            List all unit names or apply filters (``include`` or ``exclude``) to
            the list of unit names.

            :param include: If the unit name matches the provided regular
                expression, it is included in the list of unit names. A single
                regular expression (``include='.*service'``) or a list of regular
                expressions (``include=('.*service', '.*mount')``).

            :param exclude: If the unit name matches the provided regular
                expression, it is excluded from the list of unit names. A single
                regular expression (``exclude='.*service'``) or a list of regular
                expressions (``exclude=('.*service', '.*mount')``).
            """
            match = Source.NameFilter.match
            for name in sorted(self.__unit_names):
                output: str | None = name
                if include and not match(name, include):
                    output = None

                if output and exclude and match(name, exclude):
                    output = None

                if output:
                    yield output

    class Cache(Generic[T]):
        """This class is a container class for systemd units."""

        __units: dict[str, T]

        __name_filter: Source.NameFilter

        def __init__(self) -> None:
            self.__units = {}
            self.__name_filter = Source.NameFilter()

        def __iter__(self) -> Generator[T, None, None]:
            for name in self.__name_filter:
                yield self.__units[name]

        def add(self, name: str, unit: T) -> None:
            self.__units[name] = unit
            self.__name_filter.add(name)

        def get(self, name: str | None = None) -> T | None:
            if name:
                return self.__units[name]
            return None

        def filter(
            self,
            include: str | Sequence[str] | None = None,
            exclude: str | Sequence[str] | None = None,
        ) -> Generator[T, None, None]:
            """
            List all units or apply filters (``include`` or ``exclude``) to
            the list of unit.

            :param include: If the unit name matches the provided regular
                expression, it is included in the list of unit names. A single
                regular expression (``include='.*service'``) or a list of regular
                expressions (``include=('.*service', '.*mount')``).

            :param exclude: If the unit name matches the provided regular
                expression, it is excluded from the list of unit names. A single
                regular expression (``exclude='.*service'``) or a list of regular
                expressions (``exclude=('.*service', '.*mount')``).
            """
            for name in self.__name_filter.filter(include=include, exclude=exclude):
                yield self.__units[name]

        @property
        def count(self) -> int:
            return len(self.__units)

        def count_by_states(
            self,
            states: Sequence[str],
            include: str | Sequence[str] | None = None,
            exclude: str | Sequence[str] | None = None,
        ) -> dict[str, int]:
            states_normalized: list[dict[str, str]] = []
            counter: dict[str, int] = {}
            for state_spec in states:
                # state_proerty:state_value
                # for example: active_state:failed
                state_property = state_spec.split(":")[0]
                state_value = state_spec.split(":")[1]
                state: dict[str, str] = {
                    "property": state_property,
                    "value": state_value,
                    "spec": state_spec,
                }
                states_normalized.append(state)
                counter[state_spec] = 0

            for unit in self.filter(include=include, exclude=exclude):
                for state in states_normalized:
                    if getattr(unit, state["property"]) == state["value"]:
                        counter[state["spec"]] += 1

            return counter

    _user: bool = False

    def _round_1(
        self,
        value: float,
    ) -> float:
        return round(value, 1)

    def _usec_to_sec(
        self,
        usec: int,
    ) -> int:
        return int(usec / 1_000_000)

    @staticmethod
    def get_interface_name_from_unit_name(unit_name: str) -> str:
        """
        :param name: for example apt-daily.service

        :return: org.freedesktop.systemd1.Service
        """
        name_segments = unit_name.split(".")
        interface_name = name_segments[-1]
        return f"org.freedesktop.systemd1.{interface_name.title()}"

    @staticmethod
    def get_interface_name_from_object_path(object_path: str) -> str:
        """
        :param object_path: for example
            ``/org/freedesktop/systemd1/unit/apt_2ddaily_2eservice``

        :return: org.freedesktop.systemd1.Service
        """
        name_segments = object_path.split("_2e")
        interface_name = name_segments[-1]
        return f"org.freedesktop.systemd1.{interface_name.title()}"

    @staticmethod
    def is_unit_type(unit_name_or_object_path: str, type_name: UnitType) -> bool:
        return (
            re.match(".*(\\.|_2e)" + type_name + "$", unit_name_or_object_path)
            is not None
        )

    def set_user(self, user: bool) -> None:
        self._user = user

    @abstractmethod
    def get_unit(self, name: str) -> Source.Unit: ...

    @property
    @abstractmethod
    def _all_units(self) -> Generator[Source.Unit, Any, None]: ...

    @property
    def units(self) -> Source.Cache[Source.Unit]:
        cache: Source.Cache[Source.Unit] = Source.Cache()
        for unit in self._all_units:
            cache.add(unit.name, unit)
        return cache

    @property
    @abstractmethod
    def startup_time(self) -> float | None: ...

    @property
    @abstractmethod
    def _all_timers(self) -> list[Source.Timer]: ...

    @property
    def timers(self) -> Source.Cache[Source.Timer]:
        cache: Source.Cache[Source.Timer] = Source.Cache()
        for timer in self._all_timers:
            cache.add(timer.name, timer)
        return cache


class CliSource(Source):
    class Table:
        """This class reads the text tables that some systemd commands like
        ``systemctl list-units`` or ``systemctl list-timers`` produce."""

        header_row: str
        body_rows: list[str]
        column_lengths: list[int]
        columns: list[str]

        def __init__(self, stdout: str) -> None:
            """
            :param stdout: The standard output of certain systemd command line
            utilities.
            :param expected_column_headers: The expected column headers
            (for example ``('UNIT', 'LOAD', 'ACTIVE')``)
            """
            rows: list[str] = stdout.splitlines()
            self.header_row = CliSource.Table.__normalize_header(rows[0])
            self.column_lengths = CliSource.Table.__detect_lengths(self.header_row)
            self.columns = CliSource.Table.__split_row(
                self.header_row, self.column_lengths
            )
            counter = 0
            for line in rows:
                # The table footer is separted by a blank line
                if line == "":
                    break
                counter += 1
            self.body_rows = rows[1:counter]

        @staticmethod
        def __normalize_header(header_row: str) -> str:
            """Normalize the header row

            :param header_row: The first line of a systemd table output.
            """
            return header_row.lower()

        @staticmethod
        def __detect_lengths(header_row: str) -> list[int]:
            """
            :param header_row: The first line of a systemd table output.

            :return: A list of column lengths in number of characters.
            """
            column_lengths: list[int] = []
            match = re.search(r"^ +", header_row)
            if match:
                whitespace_prefix_length = match.end()
                column_lengths.append(whitespace_prefix_length)
                header_row = header_row[whitespace_prefix_length:]

            word = 0
            space = 0

            for char in header_row:
                if word and space >= 1 and char != " ":
                    column_lengths.append(word + space)
                    word = 0
                    space = 0

                if char == " ":
                    space += 1
                else:
                    word += 1

            return column_lengths

        @staticmethod
        def __split_row(line: str, column_lengths: list[int]) -> list[str]:
            columns: list[str] = []
            right = 0
            for length in column_lengths:
                left = right
                right = right + length
                columns.append(line[left:right].strip())
            columns.append(line[right:].strip())
            return columns

        @property
        def row_count(self) -> int:
            """The number of rows. Only the body rows are counted. The header row
            is not taken into account."""
            return len(self.body_rows)

        def check_header(self, column_header: Sequence[str]) -> None:
            """Check if the specified column names are present in the header row of
            the text table. Raise an exception if not.

            :param column_headers: The expected column headers
              (for example ``('UNIT', 'LOAD', 'ACTIVE')``)
            """
            for column_name in column_header:
                if self.header_row.find(column_name.lower()) == -1:
                    msg = (
                        "The column heading '{}' couldn’t found in the "
                        "table header. Possibly the table layout of systemctl "
                        "has changed."
                    )
                    raise ValueError(msg.format(column_name))

        def get_row(self, row_number: int) -> dict[str, str]:
            """Retrieve a table row as a dictionary. The keys are taken from the
            header row. The first row number is 0.

            :param row_number: The index number of the table row starting at 0.

            """
            body_columns = CliSource.Table.__split_row(
                self.body_rows[row_number], self.column_lengths
            )

            result: dict[str, str] = {}

            for index, column in enumerate(self.columns):
                if column == "":
                    key = f"column_{index}"
                else:
                    key = column
                result[key] = body_columns[index]
            return result

        def list_rows(self) -> Generator[dict[str, str], None, None]:
            """List all rows."""
            for i in range(self.row_count):
                yield self.get_row(i)

    @staticmethod
    def __execute_cli(args: str | Sequence[str]) -> str | None:
        """Execute a command on the command line (cli = command line interface))
        and capture the stdout. This is a wrapper around ``subprocess.Popen``.

        :param args: A list of programm arguments.

        :raises CheckError: If the command produces some stderr output
        or if an OSError exception occurs.

        :return: The stdout of the command.
        """
        try:
            p = subprocess.Popen(
                args,
                stderr=subprocess.PIPE,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            stdout, stderr = p.communicate()
            logger.debug("Execute command on the command line: %s", " ".join(args))
        except OSError as e:
            raise CheckError(e)

        if p.returncode != 0:
            raise CheckError(
                f"The command exits with a none-zero return code ({p.returncode})"
            )

        if stderr:
            raise CheckError(stderr)

        if stdout:
            result = stdout.decode("utf-8")
            logger.verbose("stdout:\n%s", result)
            return result
        return None

    @staticmethod
    def __convert_to_sec(fmt_timespan: str) -> float:
        """Convert a timespan format string to seconds. Take a look at the
        systemd `time-util.c
        <https://github.com/systemd/systemd/blob/master/src/basic/time-util.c>`_
        source code.

        :param fmt_timespan: for example ``2.345s`` or ``3min 45.234s`` or
        ``34min left`` or ``2 months 8 days``

        :return: The seconds
        """
        for replacement in [
            ["years", "y"],
            ["months", "month"],
            ["weeks", "w"],
            ["days", "d"],
        ]:
            fmt_timespan = fmt_timespan.replace(" " + replacement[0], replacement[1])
        seconds = {
            "y": 31536000,  # 365 * 24 * 60 * 60
            "month": 2592000,  # 30 * 24 * 60 * 60
            "w": 604800,  # 7 * 24 * 60 * 60
            "d": 86400,  # 24 * 60 * 60
            "h": 3600,  # 60 * 60
            "min": 60,
            "s": 1,
            "ms": 0.001,
        }
        result: float = 0
        for span in fmt_timespan.split():
            match = re.search(r"([\d\.]+)([a-z]+)", span)
            if match:
                value = match.group(1)
                unit = match.group(2)
                result += float(value) * seconds[unit]
        return round(float(result), 3)

    @staticmethod
    def __convert_to_timestamp(date_format: str) -> int:
        return int(
            datetime.strptime(date_format, "%a %Y-%m-%d %H:%M:%S %Z").timestamp()
        )

    def get_unit(self, name: str) -> Source.Unit:
        command = [
            "systemctl",
            "show",
            "--property",
            "Id",
            "--property",
            "ActiveState",
            "--property",
            "SubState",
            "--property",
            "LoadState",
            name,
        ]
        if self._user:
            command += ["--user"]
        stdout = CliSource.__execute_cli(command)
        if stdout is None:
            raise CheckSystemdError(f"The unit '{name}' couldn't be found.")
        rows = stdout.splitlines()

        properties: dict[str, str] = {}
        for row in rows:
            index_equal_sign = row.index("=")
            properties[row[:index_equal_sign]] = row[index_equal_sign + 1 :]

        logger.debug("Properties of unit '%s': %s", name, properties)

        return Source.Unit(
            name=properties["Id"],
            active_state=properties["ActiveState"],
            sub_state=properties["SubState"],
            load_state=properties["LoadState"],
        )

    @property
    def _all_units(self) -> Generator[Source.Unit, None, None]:
        command = ["systemctl", "list-units", "--all"]
        if self._user:
            command += ["--user"]
        stdout = CliSource.__execute_cli(command)
        if stdout:
            table_parser = self.Table(stdout)
            table_parser.check_header(("unit", "active", "sub", "load"))
            for row in table_parser.list_rows():
                yield self.Unit(
                    name=row["unit"],
                    active_state=row["active"],
                    sub_state=row["sub"],
                    load_state=row["load"],
                )

    @property
    def startup_time(self) -> float | None:
        stdout = None
        try:
            stdout = CliSource.__execute_cli(["systemd-analyze"])
        except CheckError:
            pass

        if stdout:
            # First line:
            # Startup finished in 1.672s (kernel) + 21.378s (userspace) =
            # 23.050s

            # On raspian no second line
            # Second line:
            # graphical.target reached after 1min 2.154s in userspace
            match = re.search(r"reached after (.+) in userspace", stdout)

            if not match:
                match = re.search(r" = (.+)\n", stdout)

            # Output when boot process is not finished:
            # Bootup is not yet finished. Please try again later.
            if match:
                return self._round_1(CliSource.__convert_to_sec(match.group(1)))
        return None

    @staticmethod
    def __read_timers_json(stdout: str) -> list[Source.Timer]:
        """Read the timers from the output of
        ``systemctl list-timers --all --output=json`` (systemd 246 and later).

        ``next`` and ``last`` are microseconds since the epoch. ``next`` is
        ``null`` for a timer that has no next run, and ``last`` is ``0`` for a
        timer that never ran. Both are converted to the values that the text
        table shows in its LEFT and PASSED columns: the seconds until the next
        run and the seconds since the last run.
        """
        now = time.time()
        timers: list[Source.Timer] = []
        for row in json.loads(stdout):
            next: int | None = None
            last: int | None = None
            if row["next"]:
                next = int(row["next"] / 1_000_000 - now)
            if row["last"]:
                last = int(now - row["last"] / 1_000_000)
            timers.append(Source.Timer(name=row["unit"], next=next, last=last))
        return timers

    @property
    def _all_timers(self) -> list[Source.Timer]:
        """https://github.com/systemd/systemd/blob/e0270bab43a4c37028ee32ae853037df22999767/src/systemctl/systemctl-list-units.c#L641-L689"""
        command = ["systemctl", "list-timers", "--all", "--output=json"]
        if self._user:
            command += ["--user"]
        stdout = CliSource.__execute_cli(command)
        if stdout and stdout.startswith("["):
            return CliSource.__read_timers_json(stdout)

        # systemd 245 and older ignore --output and print the text table. This
        # parsing needs their layout: a timestamp that is not set is n/a, and
        # all columns are aligned to the left.

        # NEXT                          LEFT
        # Sat 2020-05-16 15:11:15 CEST  34min left

        # LAST                          PASSED
        # Sat 2020-05-16 14:31:56 CEST  4min 20s ago

        # UNIT             ACTIVATES
        # apt-daily.timer  apt-daily.service
        timers: list[Source.Timer] = []
        if stdout:
            table_parser = CliSource.Table(stdout)
            table_parser.check_header(("unit", "left", "passed"))

            for row in table_parser.list_rows():
                name = row["unit"]

                next: int | None = None
                last: int | None = None

                def convert(value: str) -> int:
                    return int(CliSource.__convert_to_sec(value))

                if row["left"] != "n/a":
                    next = convert(row["left"])
                if row["passed"] != "n/a":
                    last = convert(row["passed"])

                timers.append(Source.Timer(name=name, next=next, last=last))
        return timers


class GiSource(CliSource):
    """
    Data source via D-Bus using the ``gi`` (GObject introspection) package.

    TODO Intherit from DataSource if the full Dbus Api is implemented

    This class holds the main entry point object of the D-Bus systemd API. See
    the section `The Manager Object
    <https://www.freedesktop.org/software/systemd/man/org.freedesktop.systemd1.html#The%20Manager%20Object>`_
    in the systemd D-Bus API.
    """

    class UnitTuple(NamedTuple):
        name: str
        """The primary unit name as string, for example ``dbus.service``"""

        description: str
        """The human readable description string, for example ``D-Bus System Message Bus``"""

        load_state: LoadState
        """The load state (i.e. whether the unit file has been loaded successfully), for example ``loaded``"""

        active_state: ActiveState
        """The active state (i.e. whether the unit is currently started or not), for example ``active``"""

        sub_state: SubState
        """The sub state (a more fine-grained version of the active state that is specific to the unit type, which the active state is not), for example ``running``"""

        followed_by: str
        """A unit that is being followed in its state by this unit, if there is any, otherwise the empty string, for example ``''``"""

        unit_object_path: str
        """The unit object path, for example ``/org/freedesktop/systemd1/unit/dbus_2eservice``"""

        job_id: str
        """If there is a job queued for the job unit, the numeric job id, 0 otherwise, for example ``0``"""

        job_type: str
        """The job type as string, for example ``''``"""

        job_object_path: str
        """The job object path, for example ``/``"""

    class Proxy:
        _object_path: str
        _interface_name: str
        _user: bool = False
        __proxy: DBusProxy | None = None

        def __init__(
            self, object_path: str, interface_name: str, user: bool = False
        ) -> None:
            self._object_path = object_path
            self._interface_name = interface_name
            self._user = user

        @property
        def _bus_type(self) -> BusType:
            if not is_dbus:
                raise CheckSystemdError("The package PyGObject (gi) is not available.")
            return BusType.SESSION if self._user else BusType.SYSTEM

        @property
        def _proxy(self) -> DBusProxy:
            if self.__proxy is None:
                if not is_dbus:
                    raise CheckSystemdError(
                        "The package PyGObject (gi) is not available."
                    )
                self.__proxy = DBusProxy.new_for_bus_sync(
                    self._bus_type,
                    DBusProxyFlags.NONE,
                    None,
                    "org.freedesktop.systemd1",
                    self._object_path,
                    self._interface_name,
                    None,
                )
            return self.__proxy

        def get(self, name: str) -> Any:
            variant = self._proxy.get_cached_property(name)
            if variant is not None:
                value = variant.unpack()
                logger.verbose(
                    "Get property '%s' from object path %s of interface %s: %s",
                    name,
                    self._object_path,
                    self._interface_name,
                    value,
                )
                return value

        @property
        def object_path(self) -> str:
            return self._object_path

        @property
        def interface_name(self) -> str:
            return self._interface_name

    class ManagerProxy(Proxy):
        def __init__(self, user: bool = False) -> None:
            super().__init__(
                "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", user
            )

        @property
        def default_target(self) -> str:
            return self._proxy.GetDefaultTarget()  # type: ignore

        @property
        def userspace_timestamp_monotonic(self) -> int:
            return self.get("UserspaceTimestampMonotonic")

        def get_object_path(self, name: str) -> str:
            return self._proxy.GetUnit("(s)", name)  # type: ignore
            # return self._proxy.call_sync('GetUnit', Variant('(s)', name), DBusCallFlags.NONE, -1, None)

        @property
        def units(self) -> list[GiSource.UnitTuple]:
            return self._proxy.ListUnits()  # type: ignore

    class UnitProxy(Proxy):
        def __init__(
            self,
            name: str | None = None,
            object_path: str | None = None,
            user: bool = False,
        ) -> None:
            if not object_path and name:
                object_path = GiSource.get_manager(user).get_object_path(name)
            if not object_path:
                raise ValueError("Either name or object_path must be set.")
            super().__init__(object_path, "org.freedesktop.systemd1.Unit", user)

        @property
        def active_state(self) -> str:
            return self.get("ActiveState")

        @property
        def sub_state(self) -> str:
            return self.get("SubState")

        @property
        def load_state(self) -> str:
            return self.get("LoadState")

        @property
        def active_enter_timestamp_monotonic(self) -> int:
            return self.get("ActiveEnterTimestampMonotonic")

    class TimerProxy(UnitProxy):
        __timer_proxy: GiSource.Proxy | None = None

        @property
        def _timer_proxy(self) -> GiSource.Proxy:
            if not self.__timer_proxy:
                self.__timer_proxy = GiSource.Proxy(
                    self._object_path, "org.freedesktop.systemd1.Timer", self._user
                )
            return self.__timer_proxy

        @property
        def last(self) -> int:
            """Microseconds since the epoch"""
            return self._timer_proxy.get("LastTriggerUSec")

        @property
        def next_realtime(self) -> int:
            """Microseconds since the epoch, set by ``OnCalendar=``"""
            return self._timer_proxy.get("NextElapseUSecRealtime")

        @property
        def next_monotonic(self) -> int:
            """Microseconds on the monotonic clock, set for example by
            ``OnUnitActiveSec=``"""
            return self._timer_proxy.get("NextElapseUSecMonotonic")

    __system_manager: ManagerProxy | None = None
    __user_manager: ManagerProxy | None = None

    @classmethod
    def get_manager(cls, user: bool = False) -> ManagerProxy:
        if user:
            if not cls.__user_manager:
                cls.__user_manager = cls.ManagerProxy(user)
            return cls.__user_manager
        else:
            if not cls.__system_manager:
                cls.__system_manager = cls.ManagerProxy(user)
            return cls.__system_manager

    @property
    def manager(self) -> ManagerProxy:
        return self.get_manager(self._user)

    @property
    def _all_units(self) -> Generator[Source.Unit, None, None]:
        for (
            name,
            _,
            load_state,
            active_state,
            sub_state,
            _,
            _,
            _,
            _,
            _,
        ) in self.manager.units:
            yield self.Unit(
                name=name,
                active_state=active_state,
                sub_state=sub_state,
                load_state=load_state,
            )

    @property
    def startup_time(self) -> float | None:
        """`src/analyze/analyze-time-data.c <https://github.com/systemd/systemd/blob/1f901c24530fb9b111126381a6ea101af8040e65/src/analyze/analyze-time-data.c#L141-L197>`"""
        unit = GiSource.UnitProxy(self.manager.default_target, user=self._user)
        # ... ActiveEnterTimestamp,
        # ActiveEnterTimestampMonotonic ... contain
        # CLOCK_REALTIME and CLOCK_MONOTONIC 64-bit microsecond timestamps of
        # the last time a unit left the inactive state, entered the active
        # state, .... The fields are 0 in case
        # such a transition has not yet been recorded on this boot.

        enter_timestamp = unit.active_enter_timestamp_monotonic
        if not enter_timestamp:
            return None
        return self._round_1(
            (enter_timestamp - self.manager.userspace_timestamp_monotonic) / 1_000_000
        )

    @property
    def _all_timers(self) -> list[Source.Timer]:
        """``next`` and ``last`` are the seconds until the next run and the
        seconds since the last run, like in ``CliSource``."""

        def is_set(usec: int) -> bool:
            # systemd uses 0 or the maximum of an unsigned 64-bit integer for a
            # timestamp that is not set.
            return 0 < usec < 2**64 - 1

        timers: list[Source.Timer] = []
        for (
            name,
            _,
            _,
            _,
            _,
            _,
            unit_object_path,
            _,
            _,
            _,
        ) in self.manager.units:
            if name.endswith(".timer"):
                timer = GiSource.TimerProxy(
                    object_path=unit_object_path, user=self._user
                )

                next_realtime = timer.next_realtime
                next_monotonic = timer.next_monotonic
                last = timer.last
                now = int(time.time() * 1_000_000)
                now_monotonic = int(time.monotonic() * 1_000_000)

                # A timer can have a realtime and a monotonic next run. The
                # earlier one counts.
                next_runs: list[int] = []
                if is_set(next_realtime):
                    next_runs.append(next_realtime - now)
                if is_set(next_monotonic):
                    next_runs.append(next_monotonic - now_monotonic)

                timers.append(
                    Source.Timer(
                        name=name,
                        next=self._usec_to_sec(min(next_runs)) if next_runs else None,
                        last=self._usec_to_sec(now - last) if is_set(last) else None,
                    )
                )
        return timers


class OptionContainer:
    """This class has the same attributes as the ``Namespace`` instance
    returned by the ``argparse`` package."""

    verbose: int
    debug: int

    # scope: units
    ignore_inactive_state: bool
    include: list[str]
    include_unit: str | None
    include_type: list[str]
    exclude: list[str]
    exclude_unit: list[str]
    exclude_type: list[str]
    expected_state: str | None

    # scope: timers
    scope_timers: bool
    timers_warning: int

    timers_critical: int

    # scope: startup_time
    scope_startup_time: bool
    warning: int
    """``-w``, ``--warning``"""

    critical: int
    """``-c``, ``--critical``"""

    # backend
    data_source: Literal["dbus", "cli"] | None

    user: bool = False
    """``--user``"""

    # performance_data
    performance_data: bool

    def __init__(self) -> None:
        self.include = []
        self.exclude = []
        self.unit = None
        self.data_source = None


opts = OptionContainer()
"""
We make is variable global to be able to access the command line arguments
everywhere in the plugin. In this variable the result of `parse_args()
<https://docs.python.org/3/library/argparse.html#argparse.ArgumentParser.parse_args>`_
is stored. It is an instance of the
`argparse.Namespace
<https://docs.python.org/3/library/argparse.html#argparse.Namespace>`_ class.
This variable is initialized in the main function. The variable is
intentionally not named ``args`` to avoid confusion with ``*args`` (Non-Keyword
Arguments).
"""


# Unit abstraction ############################################################


class CheckSystemdError(Exception):
    """Base class for exceptions in this module. All exceptions are caught by
    the decorator ``@guarded()`` on the main function and printed
    out nicely."""


class CheckSystemdRegexpError(CheckSystemdError):
    """Raised when an invalid regular expression is specified."""


class SystemdUnitTypesList(MutableSequence[str]):
    unit_types: list[str]

    def __init__(self, *args: str) -> None:
        self.unit_types = []
        self.__all_types = (
            "service",
            "socket",
            "target",
            "device",
            "mount",
            "automount",
            "timer",
            "swap",
            "path",
            "slice",
            "scope",
        )
        self.extend(list(args))

    def __len__(self) -> int:
        return len(self.unit_types)

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, int):
            return self.unit_types[index]

    def __delitem__(self, index: int | slice) -> None:
        del self.unit_types[index]

    @overload
    def __setitem__(self, index: int, unit_type: str) -> None: ...

    @overload
    def __setitem__(self, index: slice, unit_type: Iterable[str]) -> None: ...

    def __setitem__(self, index: int | slice, unit_type: str | Iterable[str]) -> None:
        if isinstance(index, int) and isinstance(unit_type, str):
            self.__check_type(unit_type)
            self.unit_types[index] = unit_type

    def __str__(self) -> str:
        return str(self.unit_types)

    def insert(self, index: int, value: str) -> None:
        self.__check_type(value)
        self.unit_types.insert(index, value)

    def __check_type(self, type: str) -> None:
        if type not in self.__all_types:
            raise ValueError(
                f"The given type '{type}' is not a valid systemd unit type."
            )

    def convert_to_regexp(self):
        return r".*\.({})$".format("|".join(self.unit_types))


Units = Source.Cache[Source.Unit]

# scope: units ################################################################


class UnitsResource(Resource):
    units: Units

    def __init__(self, units: Units) -> None:
        self.units = units

    def probe(self) -> Generator[Metric, None, None]:
        counter = 0
        for unit in self.units.filter(include=opts.include, exclude=opts.exclude):
            yield Metric(name=unit.name, value=unit, context="units")
            counter += 1

        if counter == 0:
            raise ValueError(
                "Please verify your --include-* and --exclude-* "
                "options. No units have been added for "
                "testing."
            )


class UnitsContext(Context):
    def __init__(self) -> None:
        super().__init__("units")

    def evaluate(self, metric: Metric, resource: Resource) -> Result:
        """Determines state of a given metric.

        :param metric: associated metric that is to be evaluated
        :param resource: resource that produced the associated metric
            (may optionally be consulted)

        :returns: :class:`~.result.Result`
        """
        if isinstance(metric.value, Source.Unit):
            unit = metric.value
            exitcode = unit.convert_to_exitcode()
            hint = f"{metric.name}: {unit.active_state}"
            return self.result(exitcode, metric=metric, hint=hint)

        if metric.value:
            hint = f"{metric.name}: {metric.value}"
        else:
            hint = metric.name

        # The option -u is not specifed
        if not metric.value:
            return self.result(ok, metric=metric, hint=hint)

        if (
            opts.ignore_inactive_state
            and metric.value == "failed"
            or not opts.ignore_inactive_state
            and metric.value != "active"
        ):
            return self.result(critical, metric=metric, hint=hint)
        else:
            return self.result(ok, metric=metric, hint=hint)


# scope: timers ###############################################################


class TimersResource(Resource):
    """
    Resource that calls ``systemctl list-timers --all --output=json`` on the
    command line to get informations about dead / inactive timers. There is
    one type of systemd “degradation” which is normally not detected: dead /
    inactive timers.

    :param list excludes: A list of systemd unit names to exclude from the
      checks.
    """

    source: Source

    name = "SYSTEMD"

    def __init__(self, source: Source) -> None:
        self.source = source

    def probe(self) -> Generator[Metric, None, None]:
        for timer in self.source.timers.filter(exclude=opts.exclude):
            state = ok
            if timer.next is None:
                if timer.last is None or timer.last >= opts.timers_critical:
                    state = critical
                elif timer.last >= opts.timers_warning:
                    state = warning
            yield Metric(name=timer.name, value=state, context="timers")


class TimersContext(Context):
    def __init__(self) -> None:
        super().__init__("timers")

    def evaluate(self, metric: Metric, resource: Resource):
        """Determines state of a given metric.

        :param metric: associated metric that is to be evaluated
        :param resource: resource that produced the associated metric
            (may optionally be consulted)

        :returns: :class:`~.result.Result`
        """
        return self.result(metric.value, metric=metric, hint=metric.name)


# scope: startup_time #########################################################


class StartupTimeResource(Resource):
    """Resource that calls ``systemd-analyze`` on the command line to get
    informations about the startup time.

    `src/analyze/analyze-time-data.c <https://github.com/systemd/systemd/blob/1f901c24530fb9b111126381a6ea101af8040e65/src/analyze/analyze-time-data.c#L141-L197>`_
    """

    __source: Source

    def __init__(self, source: Source) -> None:
        self.__source = source

    def probe(self) -> Generator[Metric, None, None]:
        startup_time = self.__source.startup_time
        if startup_time:
            yield Metric(
                name="startup_time",
                value=startup_time,
                context="startup_time",
            )


class StartupTimeContext(ScalarContext):
    def __init__(self) -> None:
        super().__init__("startup_time")
        if opts.scope_startup_time:
            self.warn_range = Range(opts.warning)
            self.critical_range = Range(opts.critical)

    # Metric accepts None although ScalarContext narrows the base return type.
    def performance(self, metric: Metric, resource: Resource) -> Performance | None:  # type: ignore[override]
        if not opts.performance_data:
            return None
        return Performance(
            metric.name,
            metric.value,
            metric.uom,
            self.warn_range,
            self.critical_range,
            metric.min,
            metric.max,
        )


# scope: performance_data #####################################################


class PerformanceDataResource(Resource):
    units: Units

    def __init__(self, units: Units) -> None:
        self.units = units

    def probe(self) -> Generator[Metric, None, None]:
        for state_spec, count in self.units.count_by_states(
            (
                "active_state:failed",
                "active_state:active",
                "active_state:activating",
                "active_state:inactive",
            ),
            exclude=opts.exclude,
        ).items():
            yield Metric(
                name="units_{}".format(state_spec.split(":")[1]),
                value=count,
                context="performance_data",
            )

        yield Metric(
            name="count_units", value=self.units.count, context="performance_data"
        )


class PerformanceDataContext(Context):
    def __init__(self) -> None:
        super().__init__("performance_data")

    def performance(self, metric: Metric, resource: Resource) -> Performance:
        """Derives performance data from a given metric.

        :param metric: associated metric from which performance data are
            derived
        :param resource: resource that produced the associated metric
            (may optionally be consulted)

        :returns: :class:`Perfdata` object
        """
        return Performance(label=metric.name, value=metric.value)


# Presentation: *Summary ######################################################


class SystemdSummary(Summary):
    """Format the different status lines."""

    def ok(self, results: Results) -> str:
        """Formats status line when overall state is ok.

        :param results: :class:`Results` container
        :returns: status line
        """
        if opts.include_unit:
            for result in results.most_significant:
                if isinstance(result.context, UnitsContext):
                    return f"{result}"
        return "all"

    def problem(self, results: Results) -> str:
        """Formats status line when overall state is not ok.

        :param results: :class:`~.result.Results` container

        :returns: status line
        """
        summary: list[Result] = []
        for result in results.most_significant:
            if result.context and result.context.name in [
                "startup_time",
                "units",
                "timers",
            ]:
                summary.append(result)
        return ", ".join([f"{result}" for result in summary])

    def verbose(self, results: Results) -> list[str]:
        """Provides extra lines if verbose plugin execution is requested.

        :param results: :class:`~.result.Results` container

        :returns: list of strings
        """
        summary: list[str] = []
        for result in results.most_significant:
            if result.context and result.context.name in [
                "startup_time",
                "units",
                "timers",
            ]:
                summary.append(f"{result.state}: {result}")
        return summary


# Command line interface (argparse) ###########################################


def convert_to_regexp_list(
    regexp: Sequence[str] | None = None,
    unit_names: str | Sequence[str] | None = None,
    unit_types: Sequence[str] | None = None,
) -> set[str]:
    result: set[str] = set()
    if regexp:
        for pattern in regexp:
            result.add(pattern)

    if unit_names:
        if isinstance(unit_names, str):
            unit_names = [unit_names]
        for unit_name in unit_names:
            result.add(unit_name.replace(".", "\\."))

    if unit_types:
        types = SystemdUnitTypesList(*unit_types)
        result.add(types.convert_to_regexp())

    return result


def get_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_systemd",  # To get the right command name in the README.
        formatter_class=lambda prog: argparse.RawDescriptionHelpFormatter(
            prog, width=80
        ),
        description="Copyright (c) 2014-18 Andrea Briganti "
        "<kbytesys@gmail.com>\n"
        "Copyright (c) 2019-25 Josef Friedrich <josef@friedrich.rocks>\n"
        "\n"
        "Nagios / Icinga monitoring plugin to check systemd.\n",
        epilog="Performance data:\n"
        "  - count_units\n"
        "  - startup_time\n"
        "  - units_activating\n"
        "  - units_active\n"
        "  - units_failed\n"
        "  - units_inactive\n",
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase output verbosity (use up to 3 times).",
    )

    parser.add_argument(
        "-d",
        "--debug",
        action="count",
        default=0,
        help="Increase debug verbosity (use up to 2 times): -d: info -dd: debug.",
    )

    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    # Scope: units ############################################################

    units = parser.add_argument_group(
        "Options related to unit selection",
        "By default all systemd units are checked. "
        "Use the option '-e' to exclude units\nby a regular expression. "
        "Use the option '-u' to check only one unit.",
    )

    units.add_argument(
        "-i",
        "--ignore-inactive-state",
        action="store_true",
        help="Ignore an inactive state on a specific unit. Oneshot services "
        "for example are only active while running and not enabled. "
        "The rest of the time they are inactive. This option has only "
        "an affect if it is used with the option -u.",
    )

    units.add_argument(
        "-I",
        "--include",
        metavar="REGEXP",
        action="append",
        default=[],
        help="Include systemd units to the checks. This option can be "
        "applied multiple times, for example: -I mnt-data.mount -I "
        "task.service. Regular expressions can be used to include "
        "multiple units at once, for example: "
        "-i 'user@\\d+\\.service'. "
        "For more informations see the Python documentation about "
        "regular expressions "
        "(https://docs.python.org/3/library/re.html).",
    )

    units.add_argument(
        "-u",
        "--unit",
        "--include-unit",
        type=str,
        metavar="UNIT_NAME",
        dest="include_unit",
        help="Name of the systemd unit that is being tested.",
    )

    units.add_argument(
        "--include-type",
        metavar="UNIT_TYPE",
        nargs="+",
        help="One or more unit types (for example: 'service', 'timer')",
    )

    units.add_argument(
        "-e",
        "--exclude",
        metavar="REGEXP",
        action="append",
        default=[],
        help="Exclude a systemd unit from the checks. This option can be "
        "applied multiple times, for example: -e mnt-data.mount -e "
        "task.service. Regular expressions can be used to exclude "
        "multiple units at once, for example: "
        "-e 'user@\\d+\\.service'. "
        "For more informations see the Python documentation about "
        "regular expressions "
        "(https://docs.python.org/3/library/re.html).",
    )

    units.add_argument(
        "--exclude-unit",
        metavar="UNIT_NAME",
        nargs="+",
        help="Name of the systemd unit that is being tested.",
    )

    units.add_argument(
        "--exclude-type",
        metavar="UNIT_TYPE",
        action="append",
        help="One or more unit types (for example: 'service', 'timer')",
    )

    units.add_argument(
        "--state",
        "--required",
        "--expected-state",
        choices=get_args(ActiveState),
        dest="expected_state",
        help="Specify the active state that the systemd unit must have "
        "(for example: active, inactive)",
    )

    # Scope: timers ###########################################################

    timers = parser.add_argument_group("Timers related options")

    timers.add_argument(
        "-t",
        "--timers",
        "--dead-timers",
        dest="scope_timers",
        action="store_true",
        help="Detect dead / inactive timers. A timer is dead when it has no "
        "next run. A dead timer that never ran triggers a critical state. "
        "A dead timer that ran before triggers a warning or critical state "
        "when the time since its last run reaches the value of "
        "'-W, --timers-warning' or '-C, --timers-critical'. "
        "The timers are read from "
        "'systemctl list-timers --all --output=json'. systemd 245 and older "
        "ignore '--output' and print a text table, which is parsed instead.",
    )

    timers.add_argument(
        "-W",
        "--timers-warning",
        "--dead-timers-warning",
        dest="timers_warning",
        metavar="SECONDS",
        type=float,
        default=60 * 60 * 24 * 6,
        help="Time ago in seconds for dead / inactive timers to trigger a "
        "warning state (by default 6 days).",
    )

    timers.add_argument(
        "-C",
        "--timers-critical",
        "--dead-timers-critical",
        dest="timers_critical",
        metavar="SECONDS",
        type=float,
        default=60 * 60 * 24 * 7,
        help="Time ago in seconds for dead / inactive timers to trigger a "
        "critical state (by default 7 days).",
    )

    # Scope: startup_time #####################################################

    startup_time = parser.add_argument_group("Startup time related options")

    startup_time.add_argument(
        "-n",
        "--no-startup-time",
        dest="scope_startup_time",
        action="store_false",
        default=True,
        help="Don’t check the startup time. Using this option the options "
        "'-w, --warning' and '-c, --critical' have no effect. "
        "Performance data about the startup time is collected, but "
        "no critical, warning etc. states are triggered.",
    )

    startup_time.add_argument(
        "-w",
        "--warning",
        default=60,
        type=int,
        metavar="SECONDS",
        help="Startup time in seconds to result in a warning status. The"
        " default is 60 seconds.",
    )

    startup_time.add_argument(
        "-c",
        "--critical",
        default=120,
        type=int,
        metavar="SECONDS",
        help="Startup time in seconds to result in a critical status. The"
        " default is 120 seconds.",
    )

    # Backend #################################################################

    acquisition = parser.add_argument_group("Monitoring data acquisition")
    acquisition_exclusive_group = acquisition.add_mutually_exclusive_group()

    acquisition_exclusive_group.add_argument(
        "--dbus",
        dest="data_source",
        action="store_const",
        const="dbus",
        default="cli",
        help="Use the systemd’s D-Bus API instead of parsing the text output "
        "of various systemd related command line interfaces to monitor "
        "systemd. At the moment the D-Bus backend of this plugin is "
        "only partially implemented.",
    )

    acquisition_exclusive_group.add_argument(
        "--cli",
        dest="data_source",
        action="store_const",
        const="cli",
        help="Use the text output of serveral systemd command line interface "
        "(cli) binaries to gather the required data for the monitoring "
        "process.",
    )

    acquisition.add_argument(
        "--user",
        dest="user",
        action="store_true",
        default=False,
        help="Also show user (systemctl --user) units.",
    )

    # Performance data ########################################################

    perf_data = parser.add_argument_group(
        "Performance data", "By default performance data is attached."
    )
    perf_data_exclusive_group = perf_data.add_mutually_exclusive_group()

    perf_data_exclusive_group.add_argument(
        "-P",
        "--performance-data",
        dest="performance_data",
        action="store_true",
        default=True,
        help="Attach performance data to the plugin output.",
    )

    perf_data_exclusive_group.add_argument(
        "-p",
        "--no-performance-data",
        dest="performance_data",
        action="store_false",
        help="Attach no performance data to the plugin output.",
    )

    return parser


def normalize_argparser(opts: argparse.Namespace) -> OptionContainer:
    if opts.data_source == "dbus" and not is_dbus:
        opts.data_source = "cli"

    opts.include = convert_to_regexp_list(
        regexp=opts.include, unit_names=opts.include_unit, unit_types=opts.include_type
    )

    opts.exclude = convert_to_regexp_list(
        regexp=opts.exclude, unit_names=opts.exclude_unit, unit_types=opts.exclude_type
    )

    o = cast(OptionContainer, opts)

    # del opts.include_unit
    del o.include_type
    del o.exclude_type
    del o.exclude_unit

    return o


@guarded(verbose=0)
def main() -> None:
    """The main entry point of the monitoring plugin. First the command line
    arguments are read into the variable ``opts``. The configuration of this
    ``opts`` object decides which instances of the :class:`Resource`,
    :class:`Context` and :class:`Summary` subclasses are assembled in a list
    called ``tasks``. This list is passed to the :class:`Check` class.
    """
    global opts
    opts = normalize_argparser(get_argparser().parse_args())

    logger.set_level(opts.debug)
    logger.show_levels()
    logger.verbose("Normalized argparse options: %s", opts)
    logger.verbose("is_dbus: %s", is_dbus)

    source: Source
    if opts.data_source == "dbus":
        source = GiSource()
    else:
        source = CliSource()
    source.set_user(opts.user)
    units = source.units

    if opts.include_unit is not None:
        unit = source.get_unit(opts.include_unit)
        units.add(unit.name, unit)

    tasks: list[Resource | Context | Summary] = [
        UnitsResource(units),
        UnitsContext(),
        SystemdSummary(),
        StartupTimeResource(source),
        StartupTimeContext(),
    ]

    if opts.scope_timers:
        tasks += [
            TimersResource(source),
            TimersContext(),
        ]

    if opts.performance_data:
        tasks += [
            PerformanceDataResource(units),
            PerformanceDataContext(),
        ]

    check = Check(*tasks)
    check.name = "systemd"
    check.main(opts.verbose)


if __name__ == "__main__":
    main()  # type: ignore
