"""Credential custody: the slots, the CredentialStore port and its default Kubernetes store."""

from sortyard.secrets.store import CredentialStore, CredentialStoreError, open_store, resolve

__all__ = ["CredentialStore", "CredentialStoreError", "open_store", "resolve"]
