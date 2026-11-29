"""Locate Chrome without importing the crawler or opening a browser profile."""
import os
from pathlib import Path
import platform


def chrome_candidates():
    system = platform.system()
    if system == 'Windows':
        locations = [('PROGRAMFILES', 'Google/Chrome/Application/chrome.exe'),
                     ('PROGRAMFILES(X86)', 'Google/Chrome/Application/chrome.exe'),
                     ('LOCALAPPDATA', 'Google/Chrome/Application/chrome.exe'),
                     ('LOCALAPPDATA', 'Google/Chrome Beta/Application/chrome.exe'),
                     ('LOCALAPPDATA', 'Google/Chrome Dev/Application/chrome.exe'),
                     ('LOCALAPPDATA', 'Google/Chrome SxS/Application/chrome.exe')]
        return [Path(os.environ[key]) / relative for key, relative in locations if os.environ.get(key)]
    if system == 'Darwin':
        return [Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')]
    return [Path('/usr/bin/google-chrome')]


def find_chrome():
    for path in chrome_candidates():
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None
