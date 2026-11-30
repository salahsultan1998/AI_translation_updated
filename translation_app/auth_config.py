"""Shared authentication switch for the web app and job worker."""
import os


def auth_enabled():
    """Only explicitly false values disable authentication; missing or invalid values enable it."""
    return os.environ.get('LOCATOOL_AUTH_ENABLED', 'true').strip().lower() not in {'0', 'false', 'no', 'off'}


def workspace_access_enabled():
    return os.environ.get('LOCATOOL_WORKSPACE_ACCESS_ENABLED', '').strip().lower() in {'1', 'true', 'yes', 'on'}


def workspace_access_preview_enabled():
    return os.environ.get('LOCATOOL_WORKSPACE_ACCESS_PREVIEW', '').strip().lower() in {'1', 'true', 'yes', 'on'}
