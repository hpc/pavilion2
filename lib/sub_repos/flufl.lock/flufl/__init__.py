"""Make the bundled flufl namespace take precedence on Pavilion's path."""

from pkgutil import extend_path

__path__ = extend_path(__path__, __name__)
