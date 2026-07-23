from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # App Config
    PROJECT_NAME: str = "Voice AI-Application"
    ENVIRONMENT: str = "development"
    
    # Database Settings
    POSTGRE_URL: str
    
    # API Keys
    OPENROUTER_API_KEY: str
    GROQ_API_KEY: str
    
    # Model Configurations
    TTT_MODEL: str
    SUMMARY_MODEL: str
    STT_MODEL: str
    TTS_MODEL: str
    EXTRACTION_MODEL: str

    # History context size before summary 
    CHAT_THRESHOLD: int
    
    # Pydantic configuration to load the .env file
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"  # Ignores extra fields in .env without throwing errors
    )


# Caching ensures settings are read from the .env file only ONCE on boot
@lru_cache
def get_settings() -> Settings:
    return Settings()


# Singleton instance ready to import
settings = get_settings()