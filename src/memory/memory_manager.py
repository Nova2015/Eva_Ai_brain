from .memory_retriever import retrieve_memory, retrieve_memory_items
from .memory_store import (
    add_message,
    clear_conversation_history,
    clear_user_facts,
    clear_legacy_user_data,
    get_facts,
    update_facts,
    delete_memory,
    archive_delete_memory,
    archive_forget_all_memories,
    restore_memory_archive,
    list_memory_archives,
    permanently_purge_memory_archive,
    export_memories,
    forget_all_memories,
    get_history,
    init_memory_db,
    list_memories,
    recent_chats,
    migrate_legacy_data,
    save_chat,
    save_memory as store_memory,
    supersede_memory,
    update_memory,
    upsert_user,
    validate_memory,
)


PROJECT_TERMS = (
    "project", "eva", "rag", "fastapi", "render", "github",
    "deployment", "code assistant"
)
PREFERENCE_TERMS = (
    "prefer", "like", "style", "always", "never", "use",
    "don't", "do not"
)
GOAL_TERMS = (
    "goal", "next", "plan", "build", "upgrade", "want", "need"
)
SKILL_TERMS = (
    "skill", "engineer", "developer", "designer", "ml",
    "ai", "python", "react"
)


def infer_memory_type(content: str) -> str:
    text = (content or "").lower()

    if any(term in text for term in PROJECT_TERMS):
        return "project"
    if any(term in text for term in PREFERENCE_TERMS):
        return "preference"
    if any(term in text for term in GOAL_TERMS):
        return "goal"
    if any(term in text for term in SKILL_TERMS):
        return "skill"

    return "long_term"


def save_memory(
    user_id,
    content,
    importance=1,
    memory_type=None,
    memory_tier="episodic",
    confidence=0.5,
    provenance="chat_auto",
    validation_status="unvalidated",
    superseded_by=None,
):
    return store_memory(
        user_id=user_id,
        content=content,
        memory_type=memory_type or infer_memory_type(content),
        importance=importance,
        memory_tier=memory_tier,
        confidence=confidence,
        provenance=provenance,
        validation_status=validation_status,
        superseded_by=superseded_by,
    )


class MemoryV2Manager:
    def __init__(self):
        init_memory_db()

    def save_memory(
        self,
        user_id,
        content,
        importance=1,
        memory_type=None,
        memory_tier="episodic",
        confidence=0.5,
        provenance="chat_auto",
        validation_status="unvalidated",
        superseded_by=None,
    ):
        return save_memory(
            user_id,
            content,
            importance=importance,
            memory_type=memory_type,
            memory_tier=memory_tier,
            confidence=confidence,
            provenance=provenance,
            validation_status=validation_status,
            superseded_by=superseded_by,
        )

    def retrieve_memory(self, user_id, query, limit=8):
        return retrieve_memory(user_id, query, limit=limit)

    def retrieve_items(self, user_id, query, limit=8):
        return retrieve_memory_items(user_id, query, limit=limit)

    def save_chat(self, user_id, message, response, title="Chat"):
        return save_chat(user_id, message, response, title=title)

    def list_memories(self, user_id, query="", memory_type="", limit=100):
        return list_memories(
            user_id,
            query=query,
            memory_type=memory_type,
            limit=limit,
        )

    def recent_chats(self, user_id, limit=10):
        return recent_chats(user_id, limit=limit)

    def delete_memory(self, user_id, memory_id):
        return delete_memory(user_id, memory_id)

    def archive_delete_memory(self, user_id, memory_id):
        return archive_delete_memory(user_id, memory_id)

    def archive_forget_all(self, user_id):
        return archive_forget_all_memories(user_id)

    def restore_archive(self, user_id, archive_id):
        return restore_memory_archive(user_id, archive_id)

    def list_archives(self, user_id, limit=100):
        return list_memory_archives(user_id, limit=limit)

    def purge_archive(self, user_id, archive_id, *, confirm=False):
        return permanently_purge_memory_archive(
            user_id, archive_id, confirm=confirm
        )

    def update_memory(
        self,
        user_id,
        memory_id,
        content=None,
        memory_type=None,
        importance=None,
        memory_tier=None,
        confidence=None,
        provenance=None,
        validation_status=None,
        superseded_by=None,
    ):
        return update_memory(
            user_id,
            memory_id,
            content=content,
            memory_type=memory_type,
            importance=importance,
            memory_tier=memory_tier,
            confidence=confidence,
            provenance=provenance,
            validation_status=validation_status,
            superseded_by=superseded_by,
        )

    def validate_memory(
        self,
        user_id,
        memory_id,
        validation_status="user_confirmed",
        confidence=1.0,
    ):
        return validate_memory(
            user_id,
            memory_id,
            validation_status=validation_status,
            confidence=confidence,
        )

    def supersede_memory(self, user_id, memory_id, replacement_memory_id):
        return supersede_memory(
            user_id,
            memory_id,
            replacement_memory_id,
        )

    def forget_all(self, user_id):
        return forget_all_memories(user_id)

    def export_memories(self, user_id):
        return export_memories(user_id)

    def upsert_user(self, user_id, name="", email="", role="user"):
        return upsert_user(
            user_id,
            name=name,
            email=email,
            role=role,
        )
    def add_message(self, user_id, role, content):
        return add_message(user_id, role, content)

    def get_history(self, user_id, last_n=6):
        return get_history(user_id, last_n=last_n)


    def get_facts(self, user_id):
        return get_facts(user_id)

    def update_facts(self, user_id, new_facts):
        return update_facts(user_id, new_facts)

    def get_memory_summary(self, user_id):
        facts = self.get_facts(user_id)
        history = self.get_history(user_id, last_n=4)
        parts = []
        if facts:
            import json
            parts.append(f"Known facts: {json.dumps(facts, ensure_ascii=False)}")
        if history:
            recent = "; ".join(
                f"{item['role']}: {item['content'][:80]}" for item in history
            )
            parts.append(f"Recent chat: {recent}")
        return " | ".join(parts) if parts else ""

    def extract_and_save_facts(self, user_id, text):
        """Keep legacy rule-based extraction behavior in the V2 facts store."""
        if not user_id or not isinstance(text, str):
            return False
        facts = {}
        text_lower = text.lower()
        for phrase in ("my name is ", "i'm ", "i am ", "call me "):
            if phrase in text_lower:
                idx = text_lower.index(phrase) + len(phrase)
                candidate = text[idx:idx + 30].split()[0].strip(".,!?") if text[idx:idx + 30].split() else ""
                if candidate and candidate[0].isupper():
                    facts["name"] = candidate
                break
        for phrase in ("i work as ", "i am a ", "i'm a ", "i work in "):
            if phrase in text_lower:
                idx = text_lower.index(phrase) + len(phrase)
                profession = text[idx:idx + 50].split(".")[0].strip()
                if profession:
                    facts["profession"] = profession
                break
        for phrase in ("i live in ", "i'm from ", "i am from ", "based in "):
            if phrase in text_lower:
                idx = text_lower.index(phrase) + len(phrase)
                location = text[idx:idx + 50].split(".")[0].strip()
                if location:
                    facts["location"] = location
                break
        return self.update_facts(user_id, facts) if facts else False

    def clear_user_memory(self, user_id):
        """Clear V1/V2 conversation history and facts, not long-term memories."""
        history_deleted = self.clear_conversation_history(user_id)
        facts_deleted = clear_user_facts(user_id)
        legacy = clear_legacy_user_data(user_id)
        return {
            "history_deleted": history_deleted + legacy["history_deleted"],
            "facts_deleted": facts_deleted + legacy["facts_deleted"],
        }

    def clear_conversation_history(self, user_id):
        return clear_conversation_history(user_id)

    def migrate_legacy_data(self, source_db_path=None, dry_run=True):
        return migrate_legacy_data(source_db_path=source_db_path, dry_run=dry_run)
