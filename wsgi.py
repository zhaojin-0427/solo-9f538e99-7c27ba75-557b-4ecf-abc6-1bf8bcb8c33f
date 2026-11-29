"""WSGI entry point for container deployments."""

from app import create_app

app = create_app()
