"""Fakes for OCI SDK calls: responses, errors and a configurable client."""
import oci
from circuitbreaker import CircuitBreaker, CircuitBreakerError
from oci._vendor.requests import exceptions as _vendored


def ok(data, next_page=None):
    headers = {"opc-next-page": next_page} if next_page else {}
    return oci.response.Response(200, headers, data, None)


def service_error(status, code="NotAuthorizedOrNotFound",
                  message="Authorization failed or requested resource not found."):
    return oci.exceptions.ServiceError(status, code, {}, message)


def read_timeout():
    return oci.exceptions.RequestException(_vendored.ReadTimeout("Read timed out"))


def connect_timeout():
    return oci.exceptions.ConnectTimeout()


def connection_error():
    return oci.exceptions.RequestException(_vendored.ConnectionError("Connection refused"))


def circuit_open():
    return CircuitBreakerError(CircuitBreaker(name="fake-circuit"))


class FakeClient:
    """A client whose methods are configured by keyword.

    A method may be a callable, or a dict keyed by compartment_id (or the first
    positional OCID) whose value is a result or an exception to raise. Unconfigured
    list_* methods return ok([]); any other unconfigured attribute raises AttributeError.
    """

    def __init__(self, **methods):
        self._methods = methods

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._methods:
            return self._wrap(name, self._methods[name])
        if name.startswith("list_"):
            return lambda *a, **kw: ok([])
        raise AttributeError(f"FakeClient has no configured method {name!r}")

    @staticmethod
    def _wrap(name, spec):
        def call(*args, **kwargs):
            if callable(spec):
                return spec(*args, **kwargs)
            key = kwargs.get("compartment_id", args[0] if args else None)
            if key not in spec:
                raise KeyError(f"FakeClient.{name}: no response for {key!r}")
            result = spec[key]
            if isinstance(result, BaseException):
                raise result
            return result
        return call
