from .extensions import EXTENSION_METHODS
from .knowledge import KNOWLEDGE_METHODS
from .operations import OPERATIONS_METHODS
from .protocol import ReplayRequest, ReplayResponse
from .settings import ExecutionSettingsResult, SettingsScopeParams, SettingsUpdateParams
from .workbench import WORKBENCH_METHODS

METHOD_CONTRACTS = {
    **WORKBENCH_METHODS,
    **OPERATIONS_METHODS,
    **KNOWLEDGE_METHODS,
    **EXTENSION_METHODS,
    "run.events": (ReplayRequest, ReplayResponse),
    "settings.get": (SettingsScopeParams, ExecutionSettingsResult),
    "settings.update": (SettingsUpdateParams, ExecutionSettingsResult),
}
