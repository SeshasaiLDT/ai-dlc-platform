"""Public Initiative Registry failures."""


class InitiativeRegistryError(Exception):
    """Base class for expected Registry operation failures."""


class InitiativeAlreadyExistsError(InitiativeRegistryError):
    def __init__(self, initiative_id: str) -> None:
        super().__init__(f"initiative '{initiative_id}' already exists")


class InitiativeNotFoundError(InitiativeRegistryError):
    def __init__(self, initiative_id: str) -> None:
        super().__init__(f"initiative '{initiative_id}' was not found")


class InitiativeIdentityMismatchError(InitiativeRegistryError):
    def __init__(self, initiative_id: str, profile_id: str) -> None:
        super().__init__(
            f"cannot update initiative '{initiative_id}' with profile for '{profile_id}'"
        )


class InitiativeRevisionNotFoundError(InitiativeRegistryError):
    def __init__(self, initiative_id: str, revision: int) -> None:
        super().__init__(f"revision {revision} for initiative '{initiative_id}' was not found")


class InitiativeRevisionConflictError(InitiativeRegistryError):
    def __init__(self, initiative_id: str) -> None:
        super().__init__(f"initiative '{initiative_id}' changed during the operation; retry")


class InitiativeEventDeliveryError(InitiativeRegistryError):
    """The change IS committed; only publishing its event failed. Never repeat the write."""

    def __init__(self, initiative_id: str, committed) -> None:
        super().__init__(f"initiative '{initiative_id}' changed but its event was not delivered")
        self.committed = committed
