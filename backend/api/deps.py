from fastapi import Request

from backend.queue import JobQueue


def get_queue(request: Request) -> JobQueue:
    return request.app.state.queue
