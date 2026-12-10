"""Find and safely clean up numbered copies (``name (1).ext``) left by sync clients."""

from importlib.metadata import version

__all__ = ["__version__"]

__version__ = version("numbered-copies")
