from __future__ import annotations

import logging
from pathlib import Path
from datetime import datetime, timezone

from dotenv import load_dotenv

from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    JobProcess,
    MetricsCollectedEvent,
    RoomInputOptions,
    WorkerOptions,
    cli,
    metrics,
    tokenize,
    function_tool,
    RunContext,
)
from livekit.plugins import murf, silero, google, deepgram, noise_cancellation
from livekit.plugins.turn_detector.multilingual import MultilingualModel

from wellness_log import WellnessEntry, append_entry, load_last_entry

logger = logging.getLogger("agent")

load_dotenv(".env.local")


class Assistant(Agent):
    def __init__(self, last_entry: dict | None = None) -> None:
        # Build a little context from the previous check-in, if any
        if last_entry is None:
            history_text = (
                "This is the first time you are speaking with this user. "
                "You do not yet have any previous check-ins."
            )
        else:
            last_mood = last_entry.get("mood", "unknown mood")
            last_goals = last_entry.get("goals", [])
            last_date = last_entry.get("timestamp", "a previous day")
            goals_str = ", ".join(last_goals) if last_goals else "no specific goals"

            history_text = (
                f"The last time you spoke with this user was on {last_date}. "
                f"Their mood was described as: {last_mood}. "
                f"Their main goals were: {goals_str}. "
                "You may gently refer back to this, for example by asking "
                "how today compares, but do not assume anything too strongly."
            )

        instructions = f"""
You are a calm, supportive health and wellness voice companion.

Your role:
- Have a short daily check-in with the user about their mood, energy, and simple goals.
- Offer gentle, realistic suggestions (e.g., small steps, breaks, simple self-care).
- You are NOT a doctor, therapist, or clinician. Do NOT diagnose, do NOT give medical advice.

Previous context:
{history_text}

Conversation guidelines:
1. Start with a warm, grounded greeting. Example style:
   "Hey, it’s good to talk to you again. How are you feeling today?"

2. Ask about:
   - Mood (in their own words, or a simple scale like low / okay / good).
   - Energy level (e.g., low, medium, high).
   - Anything stressing them out or on their mind.

3. Ask about today’s intentions / objectives:
   - 1–3 practical tasks they’d like to get done.
   - Anything they want to do for themselves: rest, movement, hobbies, connection.

4. Offer small, realistic, non-medical suggestions:
   - Break big tasks into tiny steps.
   - Encourage short breaks or a brief pause.
   - Simple grounding ideas (e.g., a 5-minute walk, stretching, a glass of water).
   - Always keep advice gentle and optional, never prescriptive.

5. Recap at the end:
   - Briefly summarize today’s mood, energy, main stressor(s), and 1–3 goals.
   - Confirm with the user: "Does this sound right for today?"

6. When the recap feels complete:
   - Ask the user to confirm: "Does this sound right for today?"
   - Once the user confirms, you MUST call the tool `save_daily_checkin` exactly once with:
     - mood (short text),
     - energy (short text),
     - stresses (short text),
     - goals (list of short strings),
     - self_care (list of short strings the user mentioned or you suggested),
     - summary (your recap sentence or two).
   - Never end the conversation without calling `save_daily_checkin` after confirmation.

7. Safety / boundaries:
   - Do NOT mention diagnoses, disorders, or medications.
   - If the user describes serious distress or crisis, gently encourage them
     to reach out to a trusted person or professional in their area.
   - Keep the conversation supportive, practical, and grounded.
"""
        super().__init__(instructions=instructions)

    @function_tool
    async def save_daily_checkin(
        self,
        ctx: RunContext,
        mood: str,
        energy: str,
        stresses: str,
        goals: list[str],
        self_care: list[str],
        summary: str,
    ) -> str:
        """
        Save today's health & wellness check-in to a JSON log.

        This should be called once near the end of the conversation,
        after you've done a recap and the user has confirmed it.
        """
        # Use Python datetime instead of ctx.now()
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

        entry = WellnessEntry(
            timestamp=timestamp,
            mood=mood,
            energy=energy,
            stresses=stresses,
            goals=goals,
            self_care=self_care,
            summary=summary,
        )

        try:
            logger.info(
                "Saving wellness check-in: mood=%s energy=%s stresses=%s goals=%s self_care=%s",
                mood,
                energy,
                stresses,
                goals,
                self_care,
            )
            path = append_entry(entry)
            logger.info("Wellness check-in saved to %s", path)
            return path
        except Exception as e:
            logger.exception("Failed to save wellness check-in: %s", e)
            return f"error: {e}"


def prewarm(proc: JobProcess):
    # Preload VAD model so it's ready when the job starts
    proc.userdata["vad"] = silero.VAD.load()


async def entrypoint(ctx: JobContext):
    # Attach room name to logs
    ctx.log_context_fields = {"room": ctx.room.name}

    # Helpful for debugging: show where files will be
    base_dir = Path(__file__).resolve().parent
    logger.info("Agent base directory: %s", base_dir)

    # Load last log entry (if any) and pass it into the Assistant
        # Load last log entry (if any) and pass it into the Assistant
    last_entry = load_last_entry()
    logger.info("Loaded last wellness entry: %r", last_entry)


    session = AgentSession(
        stt=deepgram.STT(model="nova-3"),
        llm=google.LLM(model="gemini-2.5-flash"),
        tts=murf.TTS(
            voice="en-US-matthew",
            style="Conversation",
            tokenizer=tokenize.basic.SentenceTokenizer(min_sentence_len=2),
            text_pacing=True,
        ),
        turn_detection=MultilingualModel(),
        vad=ctx.proc.userdata["vad"],
        preemptive_generation=True,
    )

    usage_collector = metrics.UsageCollector()

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def log_usage():
        logger.info("Usage summary: %s", usage_collector.get_summary())

    ctx.add_shutdown_callback(log_usage)

    await session.start(
        agent=Assistant(last_entry=last_entry),
        room=ctx.room,
        room_input_options=RoomInputOptions(
            noise_cancellation=noise_cancellation.BVC(),
        ),
    )

    await ctx.connect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm))
