import os

# Mindig biztonságos, nem létező értékekkel írjuk felül az env változókat teszteléshez
os.environ["ENV_FILE"] = ""
os.environ["DB_USER"] = "test_user"
os.environ["DB_PASSWORD"] = "test_password_not_real"
os.environ["DB_NAME"] = "test_db"
os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_PORT"] = "54329"
os.environ["TELEGRAM_BOT_TOKEN"] = "0000000000:TEST_TOKEN_DO_NOT_USE"
os.environ["LOG_LEVEL"] = "INFO"