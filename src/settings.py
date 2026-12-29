from pydantic_settings import BaseSettings
from typing import Literal


class Settings(BaseSettings):
    server_port: int
    database_url: str
    # Suppression des comptes (pull auprès d'auth-service). Désactivée si l'une des deux manque.
    auth_service_url: str | None = None
    deletion_token: str | None = None
    api_token: str
    jwt_secret: str

    model_config = {"env_file": ".env", "extra": "allow"}


settings = Settings()  # type: ignore[call-arg]
