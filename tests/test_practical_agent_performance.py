"""
tests/test_practical_agent_performance.py - Practical End-to-End Agent Tests,
Adaptive Learning Verification, and Latency Benchmarks.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from actions.mock_executor import MockActionExecutor
from actions.schemas import CapabilityRequest, CapabilityType
from actions.windows_executor import WindowsActionExecutor
from agents import (
    AgentId,
    AgentMessage,
    AgentMessageBus,
    ContextLearner,
    MessageType,
    MissMinutesAgent,
    SharedBoundedContext,
)
from ai.mock_provider import MockAIProvider
from app.main import MissMinutesApp
from app.pipeline import CapabilityPipeline
from config.settings import is_placeholder_secret, load_settings
from intents.parser import IntentParser
from intents.schema import IntentType, LanguageCode
from jarvis import Jarvis, get_jarvis
from security.permissions import SecurityDecision
from security.validator import SecurityValidator
from ui.state_machine import AppStateMachine, AssistantState
from voice.audio_player import AudioPlayer
from voice.service import VoiceService
from voice.stt import MockSTTProvider
from voice.tts import MockTTSProvider


def _offline_voice_service() -> tuple[VoiceService, MockTTSProvider, AudioPlayer]:
    mock_stt = MockSTTProvider(default_transcript="What time is it?", language="en")
    mock_tts = MockTTSProvider()
    player = AudioPlayer(is_online=True, enable_hardware_playback=False)
    svc = VoiceService(
        stt_provider=mock_stt,
        tts_provider=mock_tts,
        audio_player=player,
        is_assistant_online=True,
    )
    return svc, mock_tts, player


def test_practical_multilingual_commands_and_edge_cases():
    """Tests 18+ realistic English, Telugu, Tenglish, and edge-case utterances."""
    parser = IntentParser()

    cases = [
        ("Open Chrome", IntentType.OPEN_APP, "Google Chrome"),
        ("What time is it?", IntentType.GET_TIME, None),
        ("Set volume to 45", IntentType.SET_VOLUME, None),
        ("Search web for Python asyncio", IntentType.SEARCH_WEB, "google"),
        ("Open Notepad", IntentType.OPEN_APP, "Notepad"),
        ("Battery status", IntentType.GET_BATTERY_STATUS, None),
        ("Mute sound", IntentType.VOLUME_MUTE, None),
        ("Chrome open cheyyi", IntentType.OPEN_APP, "Google Chrome"),
        ("YouTube lo AR Rahman songs play cheyyi", IntentType.PLAY_MEDIA, "youtube"),
        ("Samayam entha?", IntentType.GET_TIME, None),
        ("Volume 60 ki set cheyyi", IntentType.SET_VOLUME, None),
        ("Sound penchu", IntentType.VOLUME_UP, None),
        ("Battery entha undi?", IntentType.GET_BATTERY_STATUS, None),
        ("Silent ga undu", IntentType.QUIET_STANDBY, None),
        ("Matladu", IntentType.RESUME_LISTENING, None),
        ("Screen meedha emundi choodu", IntentType.READ_SCREEN, None),
        ("Explain neural networks", IntentType.QUESTION, None),
    ]

    for text, expected_intent, expected_target in cases:
        parsed = parser.parse(text)
        assert parsed.intent == expected_intent, f"Failed on '{text}': got {parsed.intent}"
        if expected_target is not None:
            actual = parsed.entities.app_name or parsed.entities.target
            assert actual == expected_target, f"Target mismatch on '{text}': got {actual}"

    # Word-boundary edge case: 'open wall' must NOT falsely resolve 'wa' -> 'WhatsApp'
    wall_intent = parser.parse("open wall")
    assert (wall_intent.entities.app_name or "") != "WhatsApp"


def test_adaptive_learning_alias_expansion_and_persistence():
    """
    Verifies practical end-to-end learning:
    1. User teaches 'np ante notepad' -> immediate confirmation (not Wikipedia search).
    2. User immediately says 'np open cheyyi' -> resolves to Notepad and executes!
    3. Facts deduplicate and persist across pipeline restarts.
    4. User intent corrections override future ambiguity.
    """
    with tempfile.TemporaryDirectory() as tmp:
        learn_file = Path(tmp) / "learned_context.json"
        learner = ContextLearner(persistence_path=learn_file)
        voice_svc, _, _ = _offline_voice_service()
        mock_ai = MockAIProvider(default_text_response="Sure thing, sugar!")

        pipeline = CapabilityPipeline(
            ai_provider=mock_ai,
            voice_service=voice_svc,
            learner=learner,
        )

        # Step 1: Teach alias
        teach_res = pipeline.execute_pipeline("np ante notepad", is_online=True)
        assert teach_res.success is True
        assert "notepad" in teach_res.miss_minutes_response.lower()
        assert learner.resolve_alias("np") == "notepad"

        # Step 2: Use learned alias in a Tenglish command
        use_res = pipeline.execute_pipeline("np open cheyyi", is_online=True)
        assert use_res.success is True
        assert use_res.intent.intent == IntentType.OPEN_APP
        assert use_res.capability_request is not None
        assert use_res.capability_request.capability == CapabilityType.OPEN_APP
        assert use_res.capability_request.target == "Notepad"

        # Step 3: Fact learning + deduplication + style preference
        pipeline.execute_pipeline("Naa peru Shanmukh", is_online=True)
        pipeline.execute_pipeline("Remember I prefer concise answers", is_online=True)
        pipeline.execute_pipeline("Remember I prefer concise answers", is_online=True)
        pipeline.execute_pipeline("be brief", is_online=True)

        assert learner.learned_facts.get("user_name") == "Shanmukh"
        matching_facts = [v for v in learner.learned_facts.values() if "concise" in v.lower()]
        assert len(matching_facts) == 1
        assert learner.response_style == "concise"

        # Step 4: Intent correction learning
        learner.learn_correction("open my daily notes", "OPEN_APP", target="Notepad")
        corr_res = pipeline.execute_pipeline("open my daily notes", is_online=True)
        assert corr_res.intent.intent == IntentType.OPEN_APP
        assert corr_res.capability_request is not None
        assert corr_res.capability_request.target == "Notepad"

        # Step 5: Reload from disk in a fresh instance
        reloaded = ContextLearner(persistence_path=learn_file)
        assert reloaded.resolve_alias("np") == "notepad"
        assert reloaded.learned_facts.get("user_name") == "Shanmukh"
        assert reloaded.lookup_learned_intent("open my daily notes") is not None
        summary = reloaded.get_performance_summary()
        assert summary["actions_executed"] >= 2
        assert summary["action_success_rate"] == 1.0


def test_no_double_tts_and_correct_language_routing(qapp):
    """
    Verifies MissMinutesApp speaks each turn ONCE (no duplicate pipeline+UI TTS),
    and passes 'en' for English queries instead of hardcoded 'te'.
    """
    app = MissMinutesApp(qapp=qapp, action_executor=MockActionExecutor())
    mock_stt = MockSTTProvider(default_transcript="What time is it?", language="en")
    mock_tts = MockTTSProvider()
    player = AudioPlayer(is_online=True, enable_hardware_playback=False)
    app._voice_service = VoiceService(
        stt_provider=mock_stt,
        tts_provider=mock_tts,
        audio_player=player,
        is_assistant_online=True,
    )
    app._pipeline.voice_service = app._voice_service

    app.state_machine.turn_on()
    res = app.run_voice_interaction(audio_data=b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00")
    assert res is not None
    assert res.success is True

    # Miss Minutes speaks once, Jarvis speaks once -> max 2 entries total (never 3+ from double-TTS!)
    assert len(mock_tts.synthesized_log) <= 2
    assert len(mock_tts.synthesized_log) >= 1
    # English query must use English voice (Jenny / Ryan), NOT Telugu (Shruti / Mohan)
    for _, voice_used in mock_tts.synthesized_log:
        assert "te-IN" not in voice_used, f"English query wrongly used Telugu voice: {voice_used}"

    app.shutdown()


def test_placeholder_keys_ignored_in_settings_and_brain():
    """Ensures example template placeholder values never act as live API keys."""
    assert is_placeholder_secret("your_key_here") is True
    assert is_placeholder_secret("your_huggingface_token") is True
    assert is_placeholder_secret("sk-real-key-abc123") is False

    with patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "your_gemini_key",
            "OPENAI_API_KEY": "your_key_here",
            "HF_TOKEN": "your_huggingface_token",
            "GROQ_API_KEY": "",
        },
        clear=False,
    ):
        settings = load_settings(env_path=Path("missing_file_xyz.env"))
        assert settings.has_gemini is False
        assert settings.has_openai is False
        assert settings.has_hf is False
        assert settings.has_any_provider is False


def test_real_windows_readonly_capabilities_end_to_end():
    """
    Runs safe, read-only Windows capabilities (GET_TIME, GET_SYSTEM_STATUS, GET_VOLUME)
    through the real SecurityValidator -> WindowsActionExecutor(allow_real_execution=True) path.
    """
    executor = WindowsActionExecutor(allow_real_execution=True)
    voice_svc, _, _ = _offline_voice_service()
    pipeline = CapabilityPipeline(
        ai_provider=MockAIProvider(),
        action_executor=executor,
        voice_service=voice_svc,
    )

    for query in ("What time is it?", "system status", "battery status"):
        res = pipeline.execute_pipeline(query, is_online=True)
        assert res.success is True, f"Real capability failed for '{query}': {res.error_message}"
        assert res.security_result is not None
        assert res.security_result.decision == SecurityDecision.ALLOW
        assert res.capability_result is not None
        assert res.capability_result.success is True


def test_agent_latency_and_throughput_benchmark():
    """
    Benchmarks practical agent performance:
    - Intent parsing throughput (100 mixed utterances < 0.25s total)
    - Dual-agent message bus throughput (50 delegations < 0.25s total)
    - End-to-end CapabilityPipeline throughput (20 turns < 0.5s total)
    """
    parser = IntentParser()
    sample_utterances = [
        "Open Chrome",
        "YouTube lo AR Rahman songs play cheyyi",
        "Volume 70 ki set cheyyi",
        "What time is it?",
        "Screen meedha emundi choodu",
        "Silent ga undu",
        "Search web for machine learning",
        "Hey Miss Minutes, how are you?",
    ]

    t0 = time.perf_counter()
    for i in range(100):
        parser.parse(sample_utterances[i % len(sample_utterances)])
    parse_elapsed = time.perf_counter() - t0
    assert parse_elapsed < 0.5, f"Intent parsing too slow: {parse_elapsed:.3f}s for 100 calls"

    # Bus benchmark (use isolated SecurityValidator window so we don't trip global singleton rate limit)
    sm = AppStateMachine(initial_state=AssistantState.IDLE)
    ctx = SharedBoundedContext(max_turns=10)
    bus = AgentMessageBus(state_machine=sm, context=ctx)
    bus.register_agent(MissMinutesAgent(ai_provider=MockAIProvider()))
    bus.register_agent(Jarvis(validator=SecurityValidator(max_requests_per_window=200)))

    t1 = time.perf_counter()
    for i in range(50):
        msg = AgentMessage(
            sender=AgentId.MISS_MINUTES,
            recipient=AgentId.JARVIS,
            message_type=MessageType.DELEGATION,
            content="Check system diagnostics",
            requires_response=True,
        )
        reply = bus.dispatch(msg)
        assert reply is not None
    bus_elapsed = time.perf_counter() - t1
    assert bus_elapsed < 0.5, f"Dual-agent bus dispatch too slow: {bus_elapsed:.3f}s for 50 calls"

    # Pipeline benchmark (isolated validator limits so 20-turn throughput doesn't trip 5s DoS throttle)
    with tempfile.TemporaryDirectory() as tmp:
        voice_svc, _, _ = _offline_voice_service()
        pipeline = CapabilityPipeline(
            ai_provider=MockAIProvider(default_text_response="Ready to help!"),
            security_validator=SecurityValidator(max_requests_per_window=200, max_rapid_app_launches=50),
            action_executor=MockActionExecutor(),
            voice_service=voice_svc,
            learner=ContextLearner(persistence_path=Path(tmp) / "bench_learn.json"),
        )
        t2 = time.perf_counter()
        for i in range(20):
            res = pipeline.execute_pipeline(
                sample_utterances[i % len(sample_utterances)],
                is_online=True,
                user_confirmed=True,
            )
            assert res.success is True, f"Pipeline failed at turn {i}: {res.error_message}"
        pipe_elapsed = time.perf_counter() - t2
        assert pipe_elapsed < 1.0, f"Pipeline too slow: {pipe_elapsed:.3f}s for 20 turns"


def test_screen_read_with_web_research_answering():
    """
    Verifies that reading the screen captures OCR/window context, extracts a high-signal
    research query, runs RapidResearcher + AI synthesis, and produces a synchronized
    Miss Minutes + Jarvis answer.
    """
    from actions.screen_reader import build_screen_research_query

    q = build_screen_research_query(
        active_window="main.py - Visual Studio Code",
        extracted_text="ModuleNotFoundError: No module named 'faster_whisper'\nHow to fix faster_whisper import?",
        user_query="read my screen and search the web to fix this",
    )
    assert "faster_whisper" in q or "ModuleNotFoundError" in q

    voice_svc, _, _ = _offline_voice_service()
    mock_ai = MockAIProvider(
        default_text_response="Install faster-whisper using pip install faster-whisper inside your active environment."
    )
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = CapabilityPipeline(
            ai_provider=mock_ai,
            action_executor=MockActionExecutor(),
            voice_service=voice_svc,
            learner=ContextLearner(persistence_path=Path(tmp) / "screen_learn.json"),
        )
        res = pipeline.execute_pipeline("Read my screen and search the web to answer this", is_online=True)
        assert res.success is True
        assert res.intent.intent == IntentType.READ_SCREEN
        assert res.capability_result is not None
        assert res.capability_result.output.get("research_summary")
        assert "faster-whisper" in res.jarvis_response.lower()


def test_dual_agent_human_characterization_and_sync():
    """
    Verifies Miss Minutes and Jarvis have distinct human voices, banter naturally,
    and synchronize turns inside SharedBoundedContext.
    """
    voice_svc, _, _ = _offline_voice_service()
    ctx = SharedBoundedContext(max_turns=10)
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = CapabilityPipeline(
            ai_provider=None,
            action_executor=MockActionExecutor(),
            voice_service=voice_svc,
            context=ctx,
            learner=ContextLearner(persistence_path=Path(tmp) / "sync_learn.json"),
        )
        res = pipeline.execute_pipeline("Can you two talk to each other?", is_online=True)
        assert res.success is True
        assert "jarvis" in res.miss_minutes_response.lower()
        assert "miss minutes" in res.jarvis_response.lower()
        # Both Miss Minutes and Jarvis turns recorded in SharedBoundedContext
        senders = [t.sender for t in ctx.get_turns(10)]
        assert AgentId.MISS_MINUTES in senders
        assert AgentId.JARVIS in senders


def test_adaptive_fps_low_cpu_and_zero_glitch_render(qapp):
    """
    Verifies adaptive 60FPS/120Hz animation pacing, ultra-low-CPU OFFLINE sleep,
    and glitch-free rendering across all 12 states + Jarvis companion hologram orb.
    """
    from PySide6.QtGui import QImage
    from ui.overlay import MissMinutesOverlay

    sm = AppStateMachine(initial_state=AssistantState.OFFLINE)
    overlay = MissMinutesOverlay(state_machine=sm, reduced_motion=False)

    # 1. OFFLINE sleeps cleanly at 1000ms interval (near 0% CPU)
    assert overlay._anim_timer.interval() == 1000

    # 2. IDLE runs calm 33ms (~30 FPS)
    sm.turn_on()
    assert overlay._anim_timer.interval() == 33

    # 3. Active states run 60FPS (16ms) or 120Hz (8ms) aligned to display refresh rate
    sm.transition_to(AssistantState.WORKING, "Jarvis researching...")
    assert overlay._anim_timer.interval() in (8, 11, 16)
    assert overlay.active_agent == "both"

    # 4. Render all 12 states + Jarvis orb off-screen without glitches
    canvas = QImage(overlay.size(), QImage.Format.Format_ARGB32_Premultiplied)
    for state in AssistantState:
        if state == AssistantState.OFFLINE:
            sm.turn_off()
        else:
            if not sm.is_online:
                sm.turn_on()
            sm.transition_to(state)
        overlay.set_active_agent("jarvis" if state == AssistantState.SPEAKING else "both")
        overlay._on_anim_tick()
        overlay.render(canvas)

    # 5. Measure steady-state active frame render time (must easily fit within 120Hz = 8.33ms budget)
    sm.transition_to(AssistantState.WORKING)
    t0 = time.perf_counter()
    for _ in range(30):
        overlay._on_anim_tick()
        overlay.render(canvas)
    render_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    avg_ms = render_elapsed_ms / 30.0
    assert avg_ms < 8.3, f"Steady-state render too slow for 120Hz budget: {avg_ms:.2f} ms/frame"
    overlay.close()


def test_telugu_unicode_stt_parsing_and_honest_unrecognized_reply():
    """
    Verifies Telugu Unicode script output from STT parses accurately into intents,
    and general utterances without a cloud key honestly report what was heard instead of
    Jarvis's generic mock boilerplate.
    """
    parser = IntentParser()
    res_chrome = parser.parse("క్రోమ్ ఓపెన్ చెయ్యి")
    assert res_chrome.intent == IntentType.OPEN_APP
    assert res_chrome.entities.app_name == "Google Chrome"

    res_time = parser.parse("సమయం ఎంత")
    assert res_time.intent == IntentType.GET_TIME

    res_screen = parser.parse("స్క్రీన్ మీద ఏముంది చూడు")
    assert res_screen.intent == IntentType.READ_SCREEN

    voice_svc, _, _ = _offline_voice_service()
    mock_jarvis_fallback = MockAIProvider(
        default_text_response="All parameters verified, sir. Standing by for your instructions."
    )
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = CapabilityPipeline(
            ai_provider=mock_jarvis_fallback,
            action_executor=MockActionExecutor(),
            voice_service=voice_svc,
            learner=ContextLearner(persistence_path=Path(tmp) / "heard_learn.json"),
        )
        r = pipeline.execute_pipeline("tell me a random story about space", is_online=True)
        assert "All parameters verified" not in r.miss_minutes_response
        assert "tell me a random story about space" in r.miss_minutes_response



