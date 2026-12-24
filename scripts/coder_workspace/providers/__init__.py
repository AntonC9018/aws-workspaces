"""Cloud provider backends for Coder workspaces."""
from .base import Instance, Provider
from .aws import AwsProvider
from .oci import OciProvider

PROVIDERS: dict[str, type[Provider]] = {cls.name: cls for cls in (AwsProvider, OciProvider)}

__all__ = ["Instance", "Provider", "PROVIDERS", "AwsProvider", "OciProvider"]
