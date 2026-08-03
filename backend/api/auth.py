from fastapi import APIRouter, HTTPException, status

from backend.auth import authenticate, create_access_token
from backend.config import settings
from backend.schemas import TokenRequest, TokenResponse

router = APIRouter(tags=["auth"])


@router.post("/auth/token", response_model=TokenResponse)
async def issue_token(body: TokenRequest) -> TokenResponse:
    if not authenticate(body.username, body.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials"
        )
    return TokenResponse(
        access_token=create_access_token(body.username),
        expires_in=settings.jwt_expires_in,
    )
