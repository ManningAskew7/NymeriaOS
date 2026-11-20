import json


class _Executable:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


def _patch_google_request(monkeypatch, service):
    from nymeria.tools import google_workspace_service_integrations as tools

    calls = []

    def fake_request(user_id, provider, scopes, operation, **kwargs):
        calls.append(
            {
                "user_id": user_id,
                "provider": provider,
                "scopes": scopes,
                "kwargs": kwargs,
            }
        )
        return True, operation(service)

    monkeypatch.setattr(tools.auth_utils, "google_api_request", fake_request)
    return calls


def test_google_tasks_create_task_calls_tasks_api(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class TasksResource:
        def insert(self, **kwargs):
            captured.update(kwargs)
            return _Executable({"id": "task-1", "title": kwargs["body"]["title"]})

    class TasksService:
        def tasks(self):
            return TasksResource()

    calls = _patch_google_request(monkeypatch, TasksService())

    result = json.loads(
        tools.google_tasks_create_task.func(
            title="Call dentist",
            notes="Ask about Tuesday",
            due="2026-05-16T12:00:00.000Z",
            tasklist_id="list-1",
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result == {"id": "task-1", "title": "Call dentist"}
    assert captured["tasklist"] == "list-1"
    assert captured["body"]["title"] == "Call dentist"
    assert captured["body"]["notes"] == "Ask about Tuesday"
    assert captured["body"]["due"] == "2026-05-16T12:00:00.000Z"
    assert calls[0]["provider"] == "google_docs"
    assert calls[0]["kwargs"]["service_name"] == "tasks"
    assert "https://www.googleapis.com/auth/tasks" in calls[0]["scopes"]


def test_google_contacts_create_contact_calls_people_api(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class PeopleResource:
        def createContact(self, **kwargs):
            captured.update(kwargs)
            return _Executable({"resourceName": "people/c1", **kwargs["body"]})

    class PeopleService:
        def people(self):
            return PeopleResource()

    calls = _patch_google_request(monkeypatch, PeopleService())

    result = json.loads(
        tools.google_contacts_create_contact.func(
            given_name="Ada",
            family_name="Lovelace",
            email="ada@example.com",
            phone="+15551234567",
            organization="Analytical Engines",
            job_title="Researcher",
            notes="Met at conference",
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result["resourceName"] == "people/c1"
    assert captured["body"]["names"] == [{"givenName": "Ada", "familyName": "Lovelace"}]
    assert captured["body"]["emailAddresses"] == [{"value": "ada@example.com"}]
    assert captured["body"]["phoneNumbers"] == [{"value": "+15551234567"}]
    assert captured["body"]["organizations"] == [{"name": "Analytical Engines", "title": "Researcher"}]
    assert captured["body"]["biographies"] == [{"value": "Met at conference", "contentType": "TEXT_PLAIN"}]
    assert calls[0]["kwargs"]["service_name"] == "people"
    assert "https://www.googleapis.com/auth/contacts" in calls[0]["scopes"]


def test_google_drive_upload_text_file_calls_drive_api(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class FilesResource:
        def create(self, **kwargs):
            captured.update(kwargs)
            return _Executable({"id": "file-1", "name": kwargs["body"]["name"]})

    class DriveService:
        def files(self):
            return FilesResource()

    calls = _patch_google_request(monkeypatch, DriveService())

    result = json.loads(
        tools.google_drive_upload_text_file.func(
            name="notes.txt",
            content="hello",
            parent_folder_id="folder-1",
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result == {"id": "file-1", "name": "notes.txt"}
    assert captured["body"] == {"name": "notes.txt", "parents": ["folder-1"]}
    assert captured["fields"] == "id,name,mimeType,webViewLink,parents,size"
    assert captured["media_body"].mimetype() == "text/plain"
    assert calls[0]["kwargs"]["service_name"] == "drive"


def test_google_slides_replace_text_calls_batch_update(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class PresentationsResource:
        def batchUpdate(self, **kwargs):
            captured.update(kwargs)
            return _Executable({"replies": [{"replaceAllText": {"occurrencesChanged": 2}}]})

    class SlidesService:
        def presentations(self):
            return PresentationsResource()

    calls = _patch_google_request(monkeypatch, SlidesService())

    result = json.loads(
        tools.google_slides_replace_text.func(
            presentation_id="deck-1",
            contains_text="{{name}}",
            replace_text="Ada",
            match_case=True,
            page_object_ids_json='["slide-1"]',
            required_revision_id="rev-1",
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result["replies"][0]["replaceAllText"]["occurrencesChanged"] == 2
    assert captured["presentationId"] == "deck-1"
    assert captured["body"]["writeControl"] == {"requiredRevisionId": "rev-1"}
    replace_request = captured["body"]["requests"][0]["replaceAllText"]
    assert replace_request["containsText"] == {"text": "{{name}}", "matchCase": True}
    assert replace_request["replaceText"] == "Ada"
    assert replace_request["pageObjectIds"] == ["slide-1"]
    assert calls[0]["kwargs"]["service_name"] == "slides"
    assert "https://www.googleapis.com/auth/presentations" in calls[0]["scopes"]


def test_google_slides_list_fields_mask_is_balanced():
    # An unbalanced field mask makes the Slides API reject the whole request
    # with a 400, which the broad try/except in the tool masks as a generic
    # error. Guard the parentheses balance directly.
    from nymeria.tools.google_workspace_service_integrations import _SLIDES_LIST_FIELDS

    assert _SLIDES_LIST_FIELDS.count("(") == _SLIDES_LIST_FIELDS.count(")")
    # The mask must project the full text path that _slide_text walks.
    for segment in ("slides(", "pageElements(", "shape(", "text(", "textElements(", "textRun(content"):
        assert segment in _SLIDES_LIST_FIELDS


def test_google_slides_list_slides_summarizes_text(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class PresentationsResource:
        def get(self, **kwargs):
            captured.update(kwargs)
            return _Executable(
                {
                    "presentationId": kwargs["presentationId"],
                    "title": "Deck",
                    "slides": [
                        {
                            "objectId": "slide-1",
                            "pageType": "SLIDE",
                            "pageElements": [
                                {
                                    "shape": {
                                        "text": {
                                            "textElements": [
                                                {"textRun": {"content": "Hello "}},
                                                {"textRun": {"content": "world"}},
                                            ]
                                        }
                                    }
                                }
                            ],
                        }
                    ],
                }
            )

    class SlidesService:
        def presentations(self):
            return PresentationsResource()

    _patch_google_request(monkeypatch, SlidesService())

    result = json.loads(
        tools.google_slides_list_slides.func(
            presentation_id="deck-1",
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result == {
        "presentationId": "deck-1",
        "title": "Deck",
        "slides": [{"index": 1, "objectId": "slide-1", "pageType": "SLIDE", "text": "Hello world"}],
    }
    # The field mask passed to the Slides API must be syntactically valid.
    fields = captured["fields"]
    assert fields.count("(") == fields.count(")")


def test_google_chat_send_message_calls_chat_api(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class MessagesResource:
        def create(self, **kwargs):
            captured.update(kwargs)
            return _Executable({"name": "spaces/AAA/messages/BBB", "text": kwargs["body"]["text"]})

    class SpacesResource:
        def messages(self):
            return MessagesResource()

    class ChatService:
        def spaces(self):
            return SpacesResource()

    calls = _patch_google_request(monkeypatch, ChatService())

    result = json.loads(
        tools.google_chat_send_message.func(
            space_name="AAA",
            text="hello",
            thread_key="thread-1",
            request_id="request-1",
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result == {"name": "spaces/AAA/messages/BBB", "text": "hello"}
    assert captured["parent"] == "spaces/AAA"
    assert captured["body"] == {"text": "hello"}
    assert captured["threadKey"] == "thread-1"
    assert captured["requestId"] == "request-1"
    assert calls[0]["kwargs"]["service_name"] == "chat"
    assert "https://www.googleapis.com/auth/chat.messages" in calls[0]["scopes"]


def test_google_chat_list_spaces_calls_chat_api(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    captured = {}

    class SpacesResource:
        def list(self, **kwargs):
            captured.update(kwargs)
            return _Executable({"spaces": [{"name": "spaces/AAA", "displayName": "Team"}]})

    class ChatService:
        def spaces(self):
            return SpacesResource()

    _patch_google_request(monkeypatch, ChatService())

    result = json.loads(
        tools.google_chat_list_spaces.func(
            filter_query='spaceType = "SPACE"',
            page_size=3,
            config={"configurable": {"user_id": "alice"}},
        )
    )

    assert result == [{"name": "spaces/AAA", "displayName": "Team"}]
    assert captured["pageSize"] == 3
    assert captured["filter"] == 'spaceType = "SPACE"'


def test_google_workspace_missing_auth_returns_error(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    def fake_request(*args, **kwargs):
        return False, (
            "No authenticated Google account. Call "
            "request_credential(provider=\"google_docs\", kind=\"oauth\") to connect."
        )

    monkeypatch.setattr(tools.auth_utils, "google_api_request", fake_request)

    result = tools.google_tasks_list_tasklists.func()

    assert result == (
        "[Error]: No authenticated Google account. Call "
        "request_credential(provider=\"google_docs\", kind=\"oauth\") to connect."
    )


def test_google_workspace_tools_registered_with_metadata():
    from nymeria.tools import CATALOG_TOOLS
    from nymeria.tools.metadata import SecurityLevel, ToolCategory, get_tool_metadata

    safe_names = [
        "google_tasks_list_tasklists",
        "google_tasks_list_tasks",
        "google_tasks_get_task",
        "google_contacts_list_contacts",
        "google_contacts_get_contact",
        "google_drive_search_files",
        "google_drive_get_file",
        "google_drive_download_text",
        "google_slides_get_presentation",
        "google_slides_list_slides",
        "google_slides_get_page_thumbnail",
        "google_chat_list_spaces",
        "google_chat_get_space",
        "google_chat_list_members",
        "google_chat_get_member",
        "google_chat_list_messages",
        "google_chat_get_message",
    ]
    moderate_names = [
        "google_tasks_create_task",
        "google_tasks_update_task",
        "google_tasks_complete_task",
        "google_tasks_delete_task",
        "google_contacts_create_contact",
        "google_contacts_update_contact",
        "google_contacts_delete_contact",
        "google_drive_create_folder",
        "google_drive_upload_text_file",
        "google_drive_trash_file",
        "google_slides_create_presentation",
        "google_slides_create_slide",
        "google_slides_replace_text",
        "google_slides_batch_update",
        "google_chat_send_message",
        "google_chat_update_message",
        "google_chat_delete_message",
    ]

    for name in safe_names:
        assert name in CATALOG_TOOLS
        metadata = get_tool_metadata(name)
        assert metadata is not None
        assert metadata.category == ToolCategory.GOOGLE_DOCS
        assert metadata.security_level == SecurityLevel.SAFE

    for name in moderate_names:
        assert name in CATALOG_TOOLS
        metadata = get_tool_metadata(name)
        assert metadata is not None
        assert metadata.category == ToolCategory.GOOGLE_DOCS
        assert metadata.security_level == SecurityLevel.MODERATE


def test_google_workspace_tool_schemas_hide_runtime_config():
    from nymeria.tools import (
        google_contacts_create_contact,
        google_chat_send_message,
        google_drive_upload_text_file,
        google_slides_create_presentation,
        google_tasks_create_task,
    )

    assert "config" not in google_tasks_create_task.args_schema.model_json_schema()["properties"]
    assert "config" not in google_contacts_create_contact.args_schema.model_json_schema()["properties"]
    assert "config" not in google_drive_upload_text_file.args_schema.model_json_schema()["properties"]
    assert "config" not in google_slides_create_presentation.args_schema.model_json_schema()["properties"]
    assert "config" not in google_chat_send_message.args_schema.model_json_schema()["properties"]


# ---------------------------------------------------------------------------
# F3: shared _workspace_tool decorator + _render helper (boilerplate dedup)
# ---------------------------------------------------------------------------


def test_workspace_tool_decorator_passes_through_success():
    from nymeria.tools import google_workspace_service_integrations as tools

    @tools._workspace_tool("Some label")
    def f(x):
        """Sample tool."""
        return f"ok:{x}"

    # functools.wraps preserves the LLM-visible contract carriers (name +
    # docstring), which is what LangChain @tool reads to build the schema.
    assert f("hi") == "ok:hi"
    assert f.__name__ == "f"
    assert f.__doc__ == "Sample tool."


def test_workspace_tool_decorator_catches_and_labels(caplog):
    import logging

    from nymeria.tools import google_workspace_service_integrations as tools

    @tools._workspace_tool("My API label")
    def boom():
        raise ValueError("kaboom")

    with caplog.at_level(logging.ERROR, logger=tools.logger.name):
        result = boom()

    # Exact per-tool error string preserved: "[Error]: <api_label>: {e}".
    assert result == "[Error]: My API label: kaboom"
    # Log line is "<fn.__name__> failed", byte-identical to the old per-tool form.
    assert any(record.getMessage() == "boom failed" for record in caplog.records)
    assert any(record.exc_info for record in caplog.records)


def test_render_plain_success_dumps_result():
    from nymeria.tools import google_workspace_service_integrations as tools

    assert json.loads(tools._render(True, {"a": 1})) == {"a": 1}


def test_render_error_branch_formats_result():
    from nymeria.tools import google_workspace_service_integrations as tools

    assert tools._render(False, "boom message") == "[Error]: boom message"


def test_render_list_key_unwraps_named_list():
    from nymeria.tools import google_workspace_service_integrations as tools

    out = tools._render(True, {"items": [1, 2], "etag": "x"}, list_key="items")
    assert json.loads(out) == [1, 2]


def test_render_list_key_missing_returns_whole_dict():
    from nymeria.tools import google_workspace_service_integrations as tools

    # result.get(list_key, result) falls back to the whole dict when absent,
    # matching the original inline idiom.
    payload = {"nextPageToken": "p"}
    assert json.loads(tools._render(True, payload, list_key="items")) == payload


def test_render_list_key_non_dict_passthrough():
    from nymeria.tools import google_workspace_service_integrations as tools

    # success + non-dict result: the unwrap is skipped, result dumped as-is.
    assert json.loads(tools._render(True, [1, 2, 3], list_key="items")) == [1, 2, 3]


def test_google_tasks_list_tasklists_unwraps_items(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    class TaskListsResource:
        def list(self, **kwargs):
            return _Executable({"items": [{"id": "l1"}, {"id": "l2"}], "etag": "e"})

    class TasksService:
        def tasklists(self):
            return TaskListsResource()

    _patch_google_request(monkeypatch, TasksService())

    result = json.loads(
        tools.google_tasks_list_tasklists.func(config={"configurable": {"user_id": "alice"}})
    )

    assert result == [{"id": "l1"}, {"id": "l2"}]


def test_google_workspace_tool_failsoft_on_unexpected_exception(monkeypatch):
    # An exception raised inside the tool body (here, the request helper itself)
    # must be caught by the shared decorator and returned as the tool's own
    # labeled "[Error]: ..." string, preserving the fail-soft contract.
    from nymeria.tools import google_workspace_service_integrations as tools

    def boom_request(*args, **kwargs):
        raise RuntimeError("network exploded")

    monkeypatch.setattr(tools.auth_utils, "google_api_request", boom_request)

    result = tools.google_drive_get_file.func(
        file_id="f1",
        config={"configurable": {"user_id": "alice"}},
    )

    assert result == "[Error]: Google Drive metadata lookup failed: network exploded"


def test_all_workspace_tools_preserve_schema_contract():
    from langchain_core.tools import BaseTool

    from nymeria.tools.google_workspace_service_integrations import (
        GOOGLE_WORKSPACE_SERVICE_TOOLS,
    )

    # The decorator wraps every tool; confirm the whole set still exposes a
    # valid LangChain tool with the runtime config hidden from the LLM schema.
    assert len(GOOGLE_WORKSPACE_SERVICE_TOOLS) == 35
    for tool_obj in GOOGLE_WORKSPACE_SERVICE_TOOLS:
        assert isinstance(tool_obj, BaseTool)
        assert tool_obj.name.startswith("google_")
        assert tool_obj.description  # docstring survived functools.wraps
        props = tool_obj.args_schema.model_json_schema().get("properties", {})
        assert "config" not in props


# ---------------------------------------------------------------------------
# Shared drives (intake reports 0d1e, a003): Drive answers "404 File not found"
# for any shared-drive item unless the call declares supportsAllDrives, so
# every Drive call that names or lists a file must send it.
# ---------------------------------------------------------------------------


class _RecordingFiles:
    """A Drive ``files()`` resource that records each call's kwargs.

    ``get_results`` maps a fileId to what ``get`` returns; an exception value
    is raised from ``execute()`` instead, as the real client raises HttpError.
    """

    def __init__(self, *, get_results=None, update_result=None, list_result=None):
        self.calls: list[tuple[str, dict]] = []
        self._get_results = get_results or {}
        self._update_result = update_result or {}
        self._list_result = list_result or {"files": []}

    def create(self, **kwargs):
        self.calls.append(("create", kwargs))
        return _Executable({"id": "new-1", "name": kwargs["body"].get("name", "")})

    def update(self, **kwargs):
        self.calls.append(("update", kwargs))
        return _Executable(self._update_result or {"id": kwargs.get("fileId")})

    def get(self, **kwargs):
        self.calls.append(("get", kwargs))
        value = self._get_results.get(kwargs.get("fileId"), {})
        if isinstance(value, Exception):

            class _Raising:
                def execute(self_inner):
                    raise value

            return _Raising()
        return _Executable(value)

    def list(self, **kwargs):
        self.calls.append(("list", kwargs))
        return _Executable(self._list_result)


class _RecordingDrive:
    def __init__(self, files: _RecordingFiles):
        self._files = files

    def files(self):
        return self._files


def _patch_docs_drive(monkeypatch, files: _RecordingFiles):
    """Route both google_docs request helpers to a recording Drive service."""
    from nymeria.tools import google_docs

    def fake_request(user_id, provider, scopes, operation, **kwargs):
        if kwargs.get("service_name") == "docs":

            class _Docs:
                def documents(self):
                    class _D:
                        def get(self, **kw):
                            return _Executable({"title": "Brief"})

                    return _D()

            return True, operation(_Docs())
        return True, operation(_RecordingDrive(files))

    monkeypatch.setattr(google_docs.auth_utils, "google_api_request", fake_request)


_CFG = {"configurable": {"user_id": "alice"}}


def test_google_docs_create_in_shared_drive_folder_declares_all_drives(monkeypatch):
    from nymeria.tools import google_docs

    files = _RecordingFiles()
    _patch_docs_drive(monkeypatch, files)

    result = google_docs.google_docs_create.func(title="Video Brief", folder_id="shared-folder-1", config=_CFG)

    assert result.startswith("[Success]")
    (op, kwargs), = files.calls
    assert op == "create"
    assert kwargs["body"]["parents"] == ["shared-folder-1"]
    assert kwargs["supportsAllDrives"] is True


def test_google_docs_delete_trashes_shared_drive_doc_with_all_drives(monkeypatch):
    from nymeria.tools import google_docs

    files = _RecordingFiles()
    _patch_docs_drive(monkeypatch, files)

    result = google_docs.google_docs_delete.func(document_id="doc-1", config=_CFG)

    assert result == "[Success]: Moved **Brief** to trash."
    (op, kwargs), = files.calls
    assert op == "update"
    assert kwargs["body"] == {"trashed": True}
    assert kwargs["supportsAllDrives"] is True


def test_google_docs_list_includes_shared_drive_docs(monkeypatch):
    from nymeria.tools import google_docs

    files = _RecordingFiles(list_result={"files": [{"id": "d1", "name": "Shared brief"}]})
    _patch_docs_drive(monkeypatch, files)

    result = google_docs.google_docs_list.func(query="brief", config=_CFG)

    assert "Shared brief" in result
    (op, kwargs), = files.calls
    assert op == "list"
    assert kwargs["supportsAllDrives"] is True
    assert kwargs["includeItemsFromAllDrives"] is True


def test_google_drive_upload_text_file_declares_all_drives(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_upload_text_file.func(
        name="brief", content="hi", parent_folder_id="shared-folder-1", config=_CFG
    )

    (op, kwargs), = files.calls
    assert op == "create"
    assert kwargs["body"]["parents"] == ["shared-folder-1"]
    assert kwargs["supportsAllDrives"] is True


class _CapturingUploadFiles(_RecordingFiles):
    """Records the create call plus the media's content type and bytes."""

    def create(self, **kwargs):
        media = kwargs.get("media_body")
        kwargs = dict(kwargs, _media_type=media.mimetype() if media else None,
                      _media_bytes=media.getbytes(0, media.size()) if media else None)
        self.calls.append(("create", kwargs))
        return _Executable({"id": "new-1", "name": kwargs["body"].get("name", "")})


def test_google_drive_upload_text_file_converts_text_into_a_google_doc(monkeypatch):
    """Drive converts by the TARGET type in the metadata and the SOURCE type
    on the media; sending the Google type as the media's type is a 400
    "Invalid MIME type provided for the uploaded content" (measured live on
    Silk's instance, 2026-11-19, intake a003's exact call)."""
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _CapturingUploadFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_upload_text_file.func(
        name="Video Brief", content="Hook: line one", parent_folder_id="shared-folder-1",
        mime_type=" application/vnd.google-apps.document ", config=_CFG,
    )

    (op, kwargs), = files.calls
    assert op == "create"
    assert kwargs["body"]["mimeType"] == "application/vnd.google-apps.document"
    assert kwargs["_media_type"] == "text/plain"
    assert kwargs["_media_bytes"] == b"Hook: line one"


def test_google_drive_upload_text_file_converts_csv_into_a_google_sheet(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _CapturingUploadFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_upload_text_file.func(
        name="Stats", content="a,b\n1,2\n", mime_type="application/vnd.google-apps.spreadsheet", config=_CFG,
    )

    (op, kwargs), = files.calls
    assert kwargs["body"]["mimeType"] == "application/vnd.google-apps.spreadsheet"
    assert kwargs["_media_type"] == "text/csv"


def test_google_drive_upload_text_file_refuses_a_google_type_text_cannot_become(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _CapturingUploadFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    result = tools.google_drive_upload_text_file.func(
        name="Deck", content="x", mime_type="application/vnd.google-apps.presentation", config=_CFG,
    )

    assert result.startswith("[Error]: ")
    assert "application/vnd.google-apps.presentation" in result
    assert "application/vnd.google-apps.document" in result
    assert files.calls == []


def test_google_drive_upload_text_file_keeps_a_plain_type_as_is(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _CapturingUploadFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_upload_text_file.func(name="notes.md", content="# hi", mime_type="text/markdown", config=_CFG)

    (op, kwargs), = files.calls
    assert "mimeType" not in kwargs["body"]
    assert kwargs["_media_type"] == "text/markdown"


def test_google_drive_upload_text_file_blank_type_falls_back_to_plain_text(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    for blank in ("", "   "):
        files = _CapturingUploadFiles()
        _patch_google_request(monkeypatch, _RecordingDrive(files))

        tools.google_drive_upload_text_file.func(name="n.txt", content="x", mime_type=blank, config=_CFG)

        (op, kwargs), = files.calls
        assert "mimeType" not in kwargs["body"]
        assert kwargs["_media_type"] == "text/plain"


def test_google_drive_upload_text_file_google_type_match_ignores_case(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _CapturingUploadFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_upload_text_file.func(
        name="Brief", content="x", mime_type="Application/VND.Google-Apps.Document", config=_CFG
    )

    (op, kwargs), = files.calls
    assert kwargs["body"]["mimeType"] == "application/vnd.google-apps.document"
    assert kwargs["_media_type"] == "text/plain"


def test_google_drive_upload_text_file_points_a_folder_type_at_create_folder(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _CapturingUploadFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    result = tools.google_drive_upload_text_file.func(
        name="Briefs", content="", mime_type="application/vnd.google-apps.folder", config=_CFG
    )

    assert result == "[Error]: a folder cannot be uploaded; use google_drive_create_folder."
    assert files.calls == []


def test_google_drive_create_folder_declares_all_drives(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_create_folder.func(name="Briefs", parent_folder_id="shared-folder-1", config=_CFG)

    (op, kwargs), = files.calls
    assert op == "create"
    assert kwargs["body"]["parents"] == ["shared-folder-1"]
    assert kwargs["supportsAllDrives"] is True


_FOLDER_MIME = "application/vnd.google-apps.folder"


def _target(folder_id="target-1"):
    return {"id": folder_id, "name": "Briefs", "mimeType": _FOLDER_MIME}


def test_google_drive_move_file_swaps_every_old_parent_for_the_target(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    moved = {"id": "file-1", "name": "Video Brief", "parents": ["target-1"]}
    files = _RecordingFiles(
        get_results={
            "target-1": _target(),
            "file-1": {"id": "file-1", "name": "Video Brief", "parents": ["my-drive-root", "other-folder"]},
        },
        update_result=moved,
    )
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    result = json.loads(tools.google_drive_move_file.func(file_id=" file-1 ", folder_id=" target-1 ", config=_CFG))

    assert result == moved
    (t_op, t_kwargs), (f_op, f_kwargs), (u_op, u_kwargs) = files.calls
    assert (t_op, t_kwargs["fileId"], t_kwargs["supportsAllDrives"]) == ("get", "target-1", True)
    assert (f_op, f_kwargs["fileId"], f_kwargs["supportsAllDrives"]) == ("get", "file-1", True)
    assert "parents" in f_kwargs["fields"]
    assert u_op == "update"
    assert u_kwargs["fileId"] == "file-1"
    assert u_kwargs["addParents"] == "target-1"
    assert u_kwargs["removeParents"] == "my-drive-root,other-folder"
    assert u_kwargs["supportsAllDrives"] is True
    assert "parents" in u_kwargs["fields"]


def test_google_drive_move_file_keeps_target_when_it_is_already_a_parent(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles(
        get_results={"target-1": _target(), "file-1": {"id": "file-1", "parents": ["target-1", "old-1"]}}
    )
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_move_file.func(file_id="file-1", folder_id="target-1", config=_CFG)

    (u_op, u_kwargs) = files.calls[-1]
    assert u_op == "update"
    assert u_kwargs["removeParents"] == "old-1"


def test_google_drive_move_file_with_no_visible_parent_only_adds(monkeypatch):
    """A shared-with-me file, or one whose parent the user cannot see, lists
    no parents: the move adds the target and sends no empty removeParents."""
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles(get_results={"target-1": _target(), "file-1": {"id": "file-1", "name": "Shared"}})
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    tools.google_drive_move_file.func(file_id="file-1", folder_id="target-1", config=_CFG)

    (u_op, u_kwargs) = files.calls[-1]
    assert u_op == "update"
    assert u_kwargs["addParents"] == "target-1"
    assert "removeParents" not in u_kwargs


def test_google_drive_move_file_resolves_the_root_alias(monkeypatch):
    """files.get answers "root" with the real My Drive id, and a file already
    at the top of My Drive lists that real id as its parent: no write."""
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles(
        get_results={
            "root": {"id": "0AReal", "name": "My Drive", "mimeType": _FOLDER_MIME},
            "file-1": {"id": "file-1", "name": "Brief", "parents": ["0AReal"]},
            "file-2": {"id": "file-2", "name": "Elsewhere", "parents": ["folder-9"]},
        }
    )
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    already = tools.google_drive_move_file.func(file_id="file-1", folder_id="root", config=_CFG)
    tools.google_drive_move_file.func(file_id="file-2", folder_id="root", config=_CFG)

    assert already.startswith("[Info]")
    (u_op, u_kwargs) = files.calls[-1]
    assert u_op == "update"
    assert u_kwargs["addParents"] == "0AReal"
    assert u_kwargs["removeParents"] == "folder-9"
    assert [op for op, _ in files.calls].count("update") == 1


def test_google_drive_move_file_refuses_a_destination_that_is_not_a_folder(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles(
        get_results={"doc-9": {"id": "doc-9", "mimeType": "application/vnd.google-apps.document"}}
    )
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    result = tools.google_drive_move_file.func(file_id="file-1", folder_id="doc-9", config=_CFG)

    assert result == (
        "[Error]: folder_id doc-9 is not a folder (application/vnd.google-apps.document); nothing moved."
    )
    assert [op for op, _ in files.calls] == ["get"]


def test_google_drive_move_file_already_in_folder_makes_no_change(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles(
        get_results={"target-1": _target(), "file-1": {"id": "file-1", "name": "Video Brief", "parents": ["target-1"]}}
    )
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    result = tools.google_drive_move_file.func(file_id="file-1", folder_id="target-1", config=_CFG)

    assert result == "[Info]: Video Brief is already in that folder; nothing moved."
    assert [op for op, _ in files.calls] == ["get", "get"]


def test_google_drive_move_file_requires_both_ids(monkeypatch):
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles()
    _patch_google_request(monkeypatch, _RecordingDrive(files))

    no_file = tools.google_drive_move_file.func(file_id="  ", folder_id="target-1", config=_CFG)
    no_folder = tools.google_drive_move_file.func(file_id="file-1", folder_id="", config=_CFG)

    assert no_file == "[Error]: file_id is required."
    assert no_folder == "[Error]: folder_id is required."
    assert files.calls == []


def test_google_drive_move_file_stops_when_the_file_lookup_fails(monkeypatch):
    """The file's own lookup raising (as HttpError does) sends no update and
    returns the API error the shared request helper formats."""
    from nymeria.tools import google_workspace_service_integrations as tools

    files = _RecordingFiles(
        get_results={"target-1": _target(), "file-1": RuntimeError("File not found: file-1.")}
    )

    def request_like_helper(user_id, provider, scopes, operation, **kwargs):
        try:
            return True, operation(_RecordingDrive(files))
        except Exception as e:  # the real helper turns HttpError into (False, text)
            return False, f"Google Drive API error (404): {e}"

    monkeypatch.setattr(tools.auth_utils, "google_api_request", request_like_helper)

    result = tools.google_drive_move_file.func(file_id="file-1", folder_id="target-1", config=_CFG)

    assert result == "[Error]: Google Drive API error (404): File not found: file-1."
    assert [op for op, _ in files.calls] == ["get", "get"]


def test_google_drive_move_file_is_a_cataloged_moderate_drive_tool():
    from nymeria.tools import CATALOG_TOOLS, google_drive_move_file
    from nymeria.tools.metadata import SecurityLevel, ToolCategory, get_tool_metadata

    assert "google_drive_move_file" in CATALOG_TOOLS
    metadata = get_tool_metadata("google_drive_move_file")
    assert metadata is not None
    assert metadata.category == ToolCategory.GOOGLE_DOCS
    assert metadata.security_level == SecurityLevel.MODERATE
    props = google_drive_move_file.args_schema.model_json_schema()["properties"]
    assert "config" not in props
    assert {"file_id", "folder_id"} <= set(props)
