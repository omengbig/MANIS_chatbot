import sys
from app.core.database import SessionLocal
from app.services.ai_agent import AIAgentService

def main():
    print("==================================================")
    print("   AI BOOKING CHATBOT - INTERACTIVE TEST CONSOLE   ")
    print("   Connected to: Supabase + Gemini 2.5 Flash       ")
    print("   (Type 'exit' or 'quit' to stop)                 ")
    print("==================================================\n")

    db = SessionLocal()
    agent = AIAgentService(db)
    session_id = "local_console_tester"

    while True:
        try:
            user_msg = input("\nYou: ").strip()
            if not user_msg:
                continue
            if user_msg.lower() in ["exit", "quit"]:
                print("Exiting console test. Bye!")
                break

            reply = agent.process_message(
                session_id=session_id,
                incoming_text=user_msg,
                channel="FLUTTER_APP",
            )
            print(f"\nBot: {reply}")

        except (KeyboardInterrupt, EOFError):
            print("\nExiting...")
            break
        except Exception as e:
            print(f"\n[Error]: {e}")

    db.close()

if __name__ == "__main__":
    main()
