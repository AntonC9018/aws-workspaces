"""Cloud provider backends for Coder workspaces."""
from .base import Instance, Provider
from .aws import AwsProvider
from .gcp import GcpProvider
from .oci import OciProvider

PROVIDERS: dict[str, type[Provider]] = {"aws": AwsProvider, "gcp": GcpProvider, "oci": OciProvider}

__all__ = ["Instance", "Provider", "AwsProvider", "GcpProvider", "OciProvider", "PROVIDERS"]
