OmniLine future improvements

Frontend parity

- Add a read-only group-member mode to the TUI, with resolved names, cursor navigation, and Enter-to-open behavior.
- Add an explicit TUI action for opening a profile avatar with feh/geeqie or a text browser.
- Use TalkService.getProfile for contact profiles when the installed OkLine version exposes a verified callable and response shape. Do not display email or search-policy fields by default.
- Add invitee counts after validating their wire type with OkLine.

Service and data flow

- Add a focused get_chat() service operation so profile/member routes do not rebuild the complete chat list for every request.
- Decide whether configuration is immutable per process or intentionally reloadable; then avoid unnecessary repeated load_config() calls.
- Consider a shared token/backend lifecycle for CLI, TUI, and web if multiple frontends need coordinated refresh behavior.

Privacy and output

- Review cli --json/--full output: full chat serialization currently includes normalized raw contact/group data. Make raw fields explicitly opt-in and sanitize sensitive fields before release.
- Keep encrypted chunks and other backend payloads out of all normal user-facing serialization.

Web structure

- If web.py grows substantially, split route handlers from application construction and pure presentation helpers. Do not introduce Flask blueprints merely for cosmetic file separation.
- Add a small request-level chat-list cache only after measuring the cost and defining invalidation behavior.

Verification

- Add text-browser smoke tests for profile and member views in addition to conversation history.
- Add fixture coverage for profile_picture_path, contact profile fields, group metadata, URL punctuation, and mixed chronological message order.
- Test the Gunicorn application-factory target independently from the Flask test client.

Phase 4 — optional JavaScript enhancements

- Add lazy tiny-avatar loading for senders and reaction participants without removing textual names.
- Add JavaScript reaction updates so a successful POST can update the current message without a full page reload; retain the ordinary form as the fallback.
- Add optimistic reaction feedback only after the server-side POST/redirect behavior is stable.
- Consider idempotency tokens for duplicate submissions caused by retries or double-clicks.
