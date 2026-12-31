from uuid import uuid4


def start_model_session(output):
    """Record a distinct routing ID for each model attempt."""
    session = uuid4().hex
    output.update(metadata={"model_session_id": session})
    return session
