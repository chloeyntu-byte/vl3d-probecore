"""The metadata is in setup.cfg."""
import io
import os
import re

from setuptools import setup


def version():
    """From the package's text: importing it needs numpy, which may not be there yet."""
    with io.open(os.path.join('probecore', '__init__.py'), encoding='utf-8') as handle:
        return re.search(r"^__version__ = '([^']+)'", handle.read(), re.M).group(1)


setup(version=version())
