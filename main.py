import sys
import config


def preflight_check() -> bool:
    """Validates required environment variables before attempting to start the bot."""
    missing = []

    if not config.DISCORD_TOKEN or config.DISCORD_TOKEN == "your_discord_bot_token_here":
        missing.append(("DISCORD_TOKEN", "https://discord.com/developers/applications"))

    if not config.GEMINI_API_KEY or config.GEMINI_API_KEY == "your_gemini_api_key_here":
        missing.append(("GEMINI_API_KEY", "https://aistudio.google.com/"))

    if missing:
        border = "=" * 65
        print(f"\n{border}")
        print(" [!] CONFIGURATION ERROR: Missing Required Credentials")
        print(f"{border}")
        print("Please copy .env.example to .env and provide your API keys:\n")
        for key, link in missing:
            print(f"  - {key:<18} -> Get from: {link}")
        print("\nRefer to the README.md for setup instructions.")
        print(f"{border}\n")
        return False

    return True


if __name__ == '__main__':
    if preflight_check():
        import bot
        bot.run_discord_bot()
    else:
        sys.exit(1)
