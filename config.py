"""
Configuration settings for the Ollama Translation Middleware
"""

# Server settings
HOST = "0.0.0.0"  # Listen on all interfaces
PORT = 5001       # Default port

# Ollama settings
OLLAMA_API_URL = "http://123.123.123.123:11434/api/generate"
OLLAMA_MODEL = "gemma2:27b"

# Translation settings
DEFAULT_SOURCE_LANG = "auto"
DEFAULT_TARGET_LANG = "en"

# Debug mode
DEBUG = True 