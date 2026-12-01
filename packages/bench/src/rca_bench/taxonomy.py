"""Re-export: the taxonomy lives in rca_agent because reports use it too."""

from rca_agent.taxonomy import FailureCategory

__all__ = ["FailureCategory"]
