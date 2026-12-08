"""Optional supplemental capture in the disposable fixture, never admission policy."""
import os

from . import boot_observation, controller, resumption_capture


def capture_startup(session, result):
    if session is None:
        return
    if result is not None:
        try:
            session.capture(result.context, result.previous_observation,
                            result.current_observation, result.role_checks, result.schema)
        except Exception:
            pass  # Optional evidence cannot divert genuine qualification.
    if not session.sealed:
        try:
            session.close()
        except Exception:
            pass


def boot(paths, force=None):
    activation = os.environ.pop('DA_CAPTURE_CONTROL_RESUMPTION', None)
    session = None
    if activation == 'true':
        try:
            session = resumption_capture.begin_boot_capture(activation)
        except Exception:
            pass
    try:
        return controller.boot(paths, force, on_started=lambda result: capture_startup(session, result))
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def resume_published_boot(context, observer, observation, status, *, capture_session=None):
    """Native fixture replay of the real qualification result, never a readback."""
    context.startup_result = None
    result = boot_observation.resume_published_boot(context, observer, observation, status)
    capture_startup(capture_session, context.startup_result)
    return result
