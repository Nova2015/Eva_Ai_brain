"""EVA Data Governance foundation.

This package provides persistent identity and audit primitives. It does not
move, upload, expose, or delete user files.
"""

from .backup import (
    create_governance_database_backup,
    verify_governance_database_backup,
)

from .source_backup import (
    create_governed_source_file_backup,
    verify_governed_source_file_backup,
)

from .restore import (
    restore_governance_database_to_staging,
    restore_governed_source_file_to_staging,
)

from .coordinated_restore import restore_coordinated_recovery_to_staging

from .identity_store import (
    authorize_data_action,
    CLASSIFICATIONS,
    sha256_file,
    register_import,
    recover_location,
    get_record,
    list_records,
    update_location,
    record_revision,
    approve_content_revision,
    set_classification,
    set_permissions,
    set_training_approval,
    list_versions,
    list_audit_events,
    list_reconciliation_events,
    record_governance_event,
    record_reconciliation_event,
)

from .retention import (
    set_retention_policy,
    create_retention_hold,
    release_retention_hold,
    evaluate_retention_eligibility,
)

__all__ = [
    "create_governance_database_backup",
    "verify_governance_database_backup",
    "create_governed_source_file_backup",
    "verify_governed_source_file_backup",
    "restore_governance_database_to_staging",
    "restore_governed_source_file_to_staging",
    "restore_coordinated_recovery_to_staging",
    "authorize_data_action",
    "CLASSIFICATIONS",
    "sha256_file",
    "register_import",
    "recover_location",
    "get_record",
    "list_records",
    "update_location",
    "record_revision",
    "approve_content_revision",
    "set_classification",
    "set_permissions",
    "set_training_approval",
    "list_versions",
    "list_audit_events",
    "list_reconciliation_events",
    "record_governance_event",
    "record_reconciliation_event",
    "set_retention_policy",
    "create_retention_hold",
    "release_retention_hold",
    "evaluate_retention_eligibility",
]
