"""Static reading views for a small, typed, language-neutral expression IR."""

from .core import Function, Program, Unsupported, analyze

__all__ = ["Function", "Program", "Unsupported", "analyze"]
