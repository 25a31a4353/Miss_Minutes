"""
app/pipeline.py - End-to-End Multilingual Capability Pipeline.

Connects the full Phase 4 architecture:
Input -> Transcript -> Language Detection -> Intent Parser -> Structured Intent
-> Agent Delegation (Miss Minutes <-> Jarvis) -> Capability Proposal
-> Security Validator -> Safe Mock Executor -> Response Synthesis -> TTS
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional, Any

from ai.provider import AIProvider
from intents.schema import StructuredIntent, IntentType, LanguageCode
from intents.parser import IntentParser
from actions.schemas import CapabilityRequest, CapabilityResult, CapabilityType
from actions.registry import ActionRegistry
from actions.mock_executor import MockActionExecutor
from actions.windows_executor import WindowsActionExecutor
from security.permissions import SecurityDecision, SecurityValidationResult
from security.validator import SecurityValidator
from voice.service import VoiceService
from voice.tts import TTSAudioResult
from agents.bus import AgentMessageBus
from agents.context import SharedBoundedContext
from agents.message import AgentId, AgentMessage, MessageType
from agents.learner import ContextLearner
from ai.prompts import build_miss_minutes_prompt, build_jarvis_prompt, MISS_MINUTES_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


@dataclass
class PipelineExecutionResult:
    """Complete diagnostic trail of an utterance flowing through the capability pipeline."""
    raw_transcript: str
    language: LanguageCode
    intent: StructuredIntent
    delegated_to_jarvis: bool = False
    capability_request: Optional[CapabilityRequest] = None
    security_result: Optional[SecurityValidationResult] = None
    capability_result: Optional[CapabilityResult] = None
    miss_minutes_response: str = ""
    jarvis_response: str = ""
    tts_result: Optional[TTSAudioResult] = None
    voice_mood: str = "neutral"
    success: bool = True
    error_message: Optional[str] = None


class CapabilityPipeline:
    """
    Coordinated capability orchestration pipeline.
    
    Guarantees:
    - Verbatim transcript preservation without forced translation.
    - Default DENY security validation prior to any executor call.
    - Strict OFFLINE gate enforcement.
    - Bounded conversational context memory for multi-turn dialogue.
    - Real Gemini / AI conversational reasoning with personality preservation.
    """

    def __init__(
        self,
        ai_provider: Optional[AIProvider] = None,
        security_validator: Optional[SecurityValidator] = None,
        action_executor: Optional[Any] = None,
        voice_service: Optional[VoiceService] = None,
        message_bus: Optional[AgentMessageBus] = None,
        context: Optional[SharedBoundedContext] = None,
        learner: Optional[ContextLearner] = None,
    ):
        self.ai_provider = ai_provider
        self.learner = learner if learner is not None else ContextLearner()
        self.intent_parser = IntentParser(ai_provider=ai_provider, learner=self.learner)
        self.security_validator = security_validator or SecurityValidator()
        self.action_executor = action_executor or MockActionExecutor()
        self.voice_service = voice_service or VoiceService(is_assistant_online=False)
        self.bus = message_bus or AgentMessageBus()
        self.context = context if context is not None else SharedBoundedContext(max_turns=10)

    def execute_voice_pipeline(
        self,
        audio_data: Optional[bytes] = None,
        language_hint: Optional[str] = None,
        is_online: bool = True,
        user_confirmed: bool = False,
        speak: bool = True,
    ) -> PipelineExecutionResult:
        """
        Executes real voice interaction:
        Microphone capture (or provided audio) -> faster-whisper STT -> Intent -> Delegation -> Capability -> TTS.
        Silence guard: Never executes action capabilities on silence or empty audio.
        """
        if not is_online:
            return PipelineExecutionResult(
                raw_transcript="",
                language=LanguageCode.EN,
                intent=StructuredIntent(
                    intent=IntentType.UNKNOWN,
                    language=LanguageCode.EN,
                    raw_transcript="",
                    confidence=0.0,
                ),
                success=False,
                error_message="Assistant is OFFLINE: Voice pipeline is strictly blocked.",
            )

        self.voice_service.set_online(True)
        raw_wav = audio_data if audio_data is not None else self.voice_service.capture_speech()
        transcription = self.voice_service.transcribe_audio(raw_wav, language_hint=language_hint)

        if transcription.is_empty:
            fallback_msg = "I didn't quite catch that, sugar. Could you say that again?"
            tts_res = None
            if speak:
                try:
                    self.voice_service.set_online(True)
                    tts_res = self.voice_service.speak_text(
                        fallback_msg,
                        agent_name="miss_minutes",
                        language="en",
                    )
                except Exception as exc:
                    logger.warning("TTS fallback synthesis skipped: %s", exc)

            return PipelineExecutionResult(
                raw_transcript="",
                language=LanguageCode.EN,
                intent=StructuredIntent(
                    intent=IntentType.UNKNOWN,
                    language=LanguageCode.EN,
                    raw_transcript="",
                    confidence=0.0,
                ),
                success=True,
                miss_minutes_response=fallback_msg,
                tts_result=tts_res,
            )

        return self.execute_pipeline(
            utterance=transcription.raw_text,
            is_online=is_online,
            user_confirmed=user_confirmed,
            speak=speak,
            voice_mood=getattr(transcription, "voice_mood", "neutral"),
        )

    def execute_pipeline(
        self,
        utterance: str,
        is_online: bool = True,
        user_confirmed: bool = False,
        speak: bool = True,
        voice_mood: str = "neutral",
    ) -> PipelineExecutionResult:
        """
        Executes the safe mock capability pipeline from user utterance to agent response.
        """
        clean_input = utterance.strip()

        # 1. Master OFFLINE Gate
        if not is_online:
            return PipelineExecutionResult(
                raw_transcript=clean_input,
                language=LanguageCode.EN,
                intent=StructuredIntent(
                    intent=IntentType.UNKNOWN,
                    language=LanguageCode.EN,
                    raw_transcript=clean_input,
                    confidence=0.0,
                ),
                success=False,
                error_message="Assistant is OFFLINE: Pipeline processing is strictly blocked.",
            )

        # 2. Multilingual Intent Parsing (uses learned aliases & corrections first)
        intent = self.intent_parser.parse(clean_input, learner=self.learner)

        # 2b. Adaptive Context Learning & Alias Resolution
        teaching_signal = self.learner.learn_from_interaction(
            user_utterance=clean_input,
            detected_language=intent.language.value,
            executed_app=intent.entities.app_name or intent.entities.target,
        )
        if intent.entities.app_name:
            intent.entities.app_name = self.learner.resolve_alias(intent.entities.app_name)
        if intent.entities.target:
            intent.entities.target = self.learner.resolve_alias(intent.entities.target)

        result = PipelineExecutionResult(
            raw_transcript=clean_input,
            language=intent.language,
            intent=intent,
            voice_mood=voice_mood or "neutral",
        )

        # 2c. Direct confirmation for explicit teaching turns (e.g. "wa ante whatsapp", "remember X")
        if teaching_signal is not None:
            _, confirm_msg = teaching_signal
            result.miss_minutes_response = confirm_msg
            result.jarvis_response = ""
            if speak:
                try:
                    self.voice_service.set_online(True)
                    is_te = intent.language in (LanguageCode.TE, LanguageCode.TE_EN)
                    result.tts_result = self.voice_service.speak_text(
                        confirm_msg,
                        agent_name="miss_minutes",
                        language="te" if is_te else "en",
                    )
                except Exception as exc:
                    logger.warning("TTS synthesis skipped: %s", exc)
            return result

        # 3. Conversational / Informational Query (No system action required)
        if intent.intent in (IntentType.QUIET_STANDBY, IntentType.RESUME_LISTENING):
            if intent.intent == IntentType.QUIET_STANDBY:
                result.miss_minutes_response = "Sare darling, nenu silent ga untanu. Meeku emaina help kaavalante pilavandi!"
                result.jarvis_response = "Standing by quietly, sir. Call whenever you need us."
            else:
                result.miss_minutes_response = "Hey, Miss Minutes ready! Neeku em help kaavalo cheppu darling."
                result.jarvis_response = "Jarvis online. Awaiting your instructions, sir."

            if speak:
                try:
                    self.voice_service.set_online(True)
                    self.voice_service.speak_turn_taking(
                        miss_minutes_text=result.miss_minutes_response,
                        jarvis_text=result.jarvis_response,
                        language="te",
                    )
                except Exception as exc:
                    logger.warning("TTS synthesis skipped: %s", exc)

            return result

        if not intent.requires_action or intent.intent in (IntentType.CHAT, IntentType.QUESTION, IntentType.RESEARCH_EXPLAIN):
            lower_input = clean_input.lower()
            ai_resp_content = ""
            is_te = intent.language in (LanguageCode.TE, LanguageCode.TE_EN)

            if self.ai_provider and self.ai_provider.is_available():
                from ai.provider import ModelConfig
                user_ctx = self.learner.get_llm_context_prompt()
                cfg = ModelConfig(
                    system_instruction=(
                        build_miss_minutes_prompt(user_ctx)
                        + f"\n\nCurrent local voice mood signal: {voice_mood or 'neutral'}. "
                        "Adapt warmth and pacing gently; never claim certainty about the user's emotions."
                    ),
                    temperature=0.7,
                    max_tokens=400,
                )
                history_msgs = []
                for turn in self.context.get_turns(limit=self.context.max_turns):
                    r = "user" if turn.sender == AgentId.USER else "assistant"
                    history_msgs.append({"role": r, "content": turn.content})
                history_msgs.append({"role": "user", "content": clean_input})

                try:
                    ai_resp = self.ai_provider.generate_chat_response(history_msgs, config=cfg)
                    if ai_resp and ai_resp.content:
                        candidate = ai_resp.content.strip()
                        # Do not put jarvis_brain's generic mock string into Miss Minutes' mouth
                        if not (
                            getattr(ai_resp, "provider_id", "") == "mock"
                            and "All parameters verified, sir." in candidate
                        ):
                            ai_resp_content = candidate
                except Exception as exc:
                    logger.debug("AI provider chat response error: %s", exc)

            wants_joke = any(
                phrase in lower_input
                for phrase in ("tell me a joke", "make me laugh", "say something funny", "joke cheppu", "navvinchu", "navvu")
            )
            if wants_joke:
                result.miss_minutes_response = (
                    "Oka programmer coffee enduku order chesadu? Because it needed a Java update!"
                    if not is_te
                    else "Programmer coffee enduku order chesadu? Code ki konchem Java update kavali kabatti!"
                )
                result.jarvis_response = "A technically brewed solution, Miss Minutes. Mildly terrible, but operationally sound."
            elif intent.intent in (IntentType.QUESTION, IntentType.RESEARCH_EXPLAIN):
                query_topic = intent.entities.query or clean_input
                if ai_resp_content and intent.intent == IntentType.QUESTION and "research" not in lower_input:
                    result.miss_minutes_response = ai_resp_content
                    if "jarvis" in lower_input:
                        result.jarvis_response = self._generate_jarvis_partner_line(
                            miss_minutes_line=ai_resp_content,
                            user_input=clean_input,
                            task_summary=f"Answered question on {query_topic}",
                            is_te=is_te,
                            fallback="Verified on my end as well, Miss Minutes. Let me know if you'd like deeper technical notes, sir.",
                        )
                    else:
                        result.jarvis_response = ""
                else:
                    from actions.researcher import RapidResearcher
                    researcher = RapidResearcher(ai_provider=self.ai_provider)
                    user_ctx = self.learner.get_llm_context_prompt()
                    res_data = researcher.research(topic=query_topic, user_context_prompt=user_ctx)
                    findings = res_data.get("summary", f"{query_topic} gurinchi information gather chesamu.")

                    result.miss_minutes_response = (
                        f"Manchi question sugar! Hey Jarvis, {query_topic} gurinchi quick ga check chesi cheppava?"
                        if is_te
                        else f"Ooh, good question sugar! Jarvis, darlin', give us the rundown on {query_topic}!"
                    )
                    result.jarvis_response = ai_resp_content or f"Right away, Miss Minutes. {findings}"

            else:
                wants_banter = any(
                    p in lower_input
                    for p in ("talk to each other", "banter", "both of you", "miss minutes and jarvis", "jarvis and miss minutes")
                )
                if wants_banter:
                    default_mm = (
                        "Hey Jarvis, tell our friend here we make the best team on this timeline—even if you do organize your clock gears alphabetically!"
                    )
                    result.miss_minutes_response = ai_resp_content or default_mm
                    result.jarvis_response = self._generate_jarvis_partner_line(
                        miss_minutes_line=result.miss_minutes_response,
                        user_input=clean_input,
                        task_summary="Friendly human banter between Miss Minutes and Jarvis",
                        is_te=is_te,
                        fallback="Efficiency is not a flaw, Miss Minutes—though I must admit your charm keeps this desktop far livelier than my diagnostics alone ever could.",
                    )
                elif ai_resp_content:
                    result.miss_minutes_response = ai_resp_content
                    if "jarvis" in lower_input or any(g in lower_input for g in ("namaskaram", "hello both")):
                        result.jarvis_response = self._generate_jarvis_partner_line(
                            miss_minutes_line=ai_resp_content,
                            user_input=clean_input,
                            task_summary="Greeting or direct mention of Jarvis",
                            is_te=is_te,
                            fallback="Good to see you as well, sir. Miss Minutes and I are synchronized and ready.",
                        )
                    else:
                        result.jarvis_response = ""
                elif any(w in lower_input for w in ("ela unnavu", "bagunnava", "how are you")):
                    result.miss_minutes_response = (
                        "Nenu super ga unnanu darling! Jarvis kuda full form lo unnadu. How are you doing today?"
                        if is_te
                        else "Doin' mighty fine, sugar! Keeping Jarvis on his toes—how are you holding up today?"
                    )
                    result.jarvis_response = (
                        "Always keeping up with her pace, sir. All systems steady."
                        if "jarvis" in lower_input or "both" in lower_input
                        else ""
                    )
                elif any(w in lower_input for w in ("nuvvu evaru", "evaru", "who are you")):
                    result.miss_minutes_response = "Nenu Miss Minutes ni, your lively TVA companion! And my favorite overachiever Jarvis is right here beside me."
                    result.jarvis_response = "Jarvis, at your service, sir. Someone has to keep an eye on the clock while she charms the room."
                else:
                    if any(g in lower_input for g in ("namaskaram", "hello", "hi ", "hey ", "good morning", "good evening")) or lower_input in ("hi", "hey", "hello"):
                        result.miss_minutes_response = (
                            "Hey, nenu Miss Minutes ni! Enti ivala chala workload undhi anukunta. Neeku eh help kavalo cheppu!"
                            if is_te
                            else "Hey there! I'm Miss Minutes—what can I help you get done right now?"
                        )
                    else:
                        if voice_mood in ("frustrated", "low"):
                            result.miss_minutes_response = (
                                "Parledhu darling, slow ga teesukundam. Nenu screen chusi, web lo check chesi, step-by-step help chestanu."
                                if is_te
                                else "No worries, sugar. We’ll take it one step at a time—I can read the screen and check the web with you."
                            )
                        elif voice_mood in ("positive", "energetic", "playful"):
                            result.miss_minutes_response = (
                                "Aha, nice energy darling! Nenu ready—screen scan, web research, joke, edaina cheppu!"
                                if is_te
                                else "Now that’s the energy I like, sugar! I’m ready for screen scans, web research, or a properly questionable joke."
                            )
                        else:
                            result.miss_minutes_response = (
                                f"Nenu '{clean_input}' ani vinnanu darling! Screen read cheyyadam, web search cheyyadam, or apps open cheyyadam lo help chestanu."
                                if is_te
                                else f"I heard '{clean_input}', sugar. I can read your screen, research the web, or operate approved apps safely."
                            )
                    if "namaskaram" in lower_input or "jarvis" in lower_input:
                        result.jarvis_response = "Right here beside her, sir. Whenever you need apps, research, or screen help, just say the word."
                    else:
                        result.jarvis_response = ""

            # Bounded context tracking (include Jarvis turn when he spoke so both stay synchronized!)
            self.context.add_message(AgentMessage(
                sender=AgentId.USER,
                recipient=AgentId.MISS_MINUTES,
                message_type=MessageType.CHAT,
                content=clean_input,
            ))
            self.context.add_message(AgentMessage(
                sender=AgentId.MISS_MINUTES,
                recipient=AgentId.USER,
                message_type=MessageType.CHAT,
                content=result.miss_minutes_response,
            ))
            if result.jarvis_response:
                self.context.add_message(AgentMessage(
                    sender=AgentId.JARVIS,
                    recipient=AgentId.USER,
                    message_type=MessageType.CHAT,
                    content=result.jarvis_response,
                ))

            if speak:
                try:
                    self.voice_service.set_online(True)
                    if result.jarvis_response:
                        self.voice_service.speak_turn_taking(
                            miss_minutes_text=result.miss_minutes_response,
                            jarvis_text=result.jarvis_response,
                            language="te" if is_te else "en",
                        )
                    else:
                        result.tts_result = self.voice_service.speak_text(
                            result.miss_minutes_response,
                            agent_name="miss_minutes",
                            language="te" if is_te else "en",
                        )
                except Exception as exc:
                    logger.warning("TTS synthesis skipped: %s", exc)

            return result

        # 4. System Capability Execution Required -> Delegate to Jarvis
        result.delegated_to_jarvis = True

        # Formulate capability request based on intent
        cap_type = self._map_intent_to_capability(intent.intent)
        if cap_type is None:
            result.success = False
            result.error_message = f"No allowable capability mapped for intent {intent.intent.value}"
            result.miss_minutes_response = "I'm sorry sugar, I don't know how to do that just yet."
            return result

        params = {
            "level": intent.entities.volume_level,
            "url": intent.entities.website_url,
        }
        if cap_type in (CapabilityType.VOLUME_UP, CapabilityType.VOLUME_DOWN):
            params["steps"] = 3

        cap_request = CapabilityRequest(
            capability=cap_type,
            target=intent.entities.target or intent.entities.app_name,
            query=intent.entities.query,
            parameters=params,
            requested_by="jarvis",
        )
        result.capability_request = cap_request

        # Post delegation message to AgentMessageBus if Jarvis is registered
        if self.bus.get_agent(AgentId.JARVIS):
            try:
                self.bus.dispatch(AgentMessage(
                    sender=AgentId.MISS_MINUTES,
                    recipient=AgentId.JARVIS,
                    message_type=MessageType.DELEGATION,
                    content=f"Jarvis, could you take care of {intent.intent.value} for our friend?",
                    metadata={"capability_request": cap_request.model_dump()},
                ))
            except Exception as bus_err:
                logger.debug("Bus dispatch skipped: %s", bus_err)

        # 5. Security Validation Gate
        sec_result = self.security_validator.validate_capability_request(
            request=cap_request,
            is_assistant_online=is_online,
            user_confirmed=user_confirmed,
        )
        result.security_result = sec_result

        if sec_result.decision == SecurityDecision.DENY:
            result.success = False
            result.error_message = f"Security block: {sec_result.reason}"
            result.jarvis_response = f"I cannot permit that operation, sir. {sec_result.reason}"
            result.miss_minutes_response = f"Hold your horses! Jarvis says that's not allowed right now."
            return result

        if sec_result.decision == SecurityDecision.REQUIRES_CONFIRMATION:
            result.success = False
            result.error_message = f"Confirmation required: {sec_result.reason}"
            result.jarvis_response = "Awaiting user confirmation before proceeding."
            result.miss_minutes_response = "Are you sure you want to proceed with this, sugar?"
            return result

        # 6. Execute via Action Executor (Real or Mock)
        cap_exec_result = self.action_executor.execute(cap_request)
        result.capability_result = cap_exec_result
        self.learner.record_action_outcome(
            cap_type.value,
            success=bool(cap_exec_result.success),
            target=cap_request.target,
        )

        # 7. Agent Response Synthesis (Humanized, Synchronized Collaboration)
        if cap_exec_result.success:
            is_te = intent.language in (LanguageCode.TE, LanguageCode.TE_EN)
            result.jarvis_response = f"Handled cleanly, Miss Minutes—{cap_type.value.lower().replace('_', ' ')} is done."

            # Capability-specific verified & conversational feedback
            if cap_type == CapabilityType.GET_TIME:
                time_val = ""
                if isinstance(cap_exec_result.output, dict):
                    time_val = cap_exec_result.output.get("time") or cap_exec_result.output.get("formatted", "")
                elif isinstance(cap_exec_result.output, str):
                    time_val = cap_exec_result.output
                result.miss_minutes_response = f"Ippudu time {time_val}, darling!" if is_te else f"The current time is {time_val}, sugar!"
                result.jarvis_response = "Right on schedule, Miss Minutes."

            elif cap_type == CapabilityType.GET_BATTERY_STATUS:
                batt_val = "100"
                if isinstance(cap_exec_result.output, dict):
                    batt_val = str(cap_exec_result.output.get("percent", "100"))
                result.miss_minutes_response = f"Battery {batt_val}% undi, sugar!" if is_te else f"Your battery is at {batt_val}%, sugar!"
                result.jarvis_response = (
                    "Power reserves are comfortable, sir."
                    if int(batt_val) >= 30
                    else "I would recommend plugging in the charger soon, sir."
                )

            elif cap_type == CapabilityType.GET_VOLUME:
                vol_val = "70"
                if isinstance(cap_exec_result.output, dict):
                    vol_val = str(cap_exec_result.output.get("current_volume", cap_exec_result.output.get("level", "70")))
                result.miss_minutes_response = f"System volume {vol_val}% undi, darling!" if is_te else f"System volume is currently at {vol_val}%, darling!"
                result.jarvis_response = "Audio levels verified, sir."

            elif cap_type == CapabilityType.GET_SYSTEM_STATUS:
                cpu_val = "10"
                ram_val = "50"
                if isinstance(cap_exec_result.output, dict):
                    cpu_val = str(cap_exec_result.output.get("cpu_percent", "10"))
                    ram_val = str(cap_exec_result.output.get("ram_percent", "50"))
                result.miss_minutes_response = f"System CPU is at {cpu_val}% and RAM is at {ram_val}%, sugar!"
                result.jarvis_response = "Everything is humming smoothly—no processor strain on my watch, Miss Minutes."

            elif cap_type in (CapabilityType.PLAY_YOUTUBE, CapabilityType.SEARCH_YOUTUBE):
                song_name = intent.entities.query or "music"
                result.miss_minutes_response = f"YouTube lo {song_name} play chestunna, darling!" if is_te else f"Playing {song_name} on YouTube for ya, darling!"
                result.jarvis_response = f"Stream for '{song_name}' dispatched to YouTube cleanly, sir."

            elif cap_type == CapabilityType.SEARCH_WEB:
                search_q = intent.entities.query or "that"
                result.miss_minutes_response = f"Google lo {search_q} search chesanu, sugar!" if is_te else f"I pulled up the search for {search_q} on Google for ya, sugar!"
                result.jarvis_response = f"Search results for '{search_q}' are up in your browser, sir."

            elif cap_type == CapabilityType.OPEN_APP:
                app_name = intent.entities.app_name or "that app"
                if "whatsapp" in app_name.lower():
                    result.miss_minutes_response = "Sure darling, WhatsApp open chestunnanu!"
                    result.jarvis_response = "WhatsApp is ready for your messages, sir."
                elif "chrome" in app_name.lower():
                    result.miss_minutes_response = "Google Chrome open chesanu darling!"
                    result.jarvis_response = "Chrome is launched and ready, sir—try not to open fifty tabs at once."
                else:
                    result.miss_minutes_response = f"{app_name} open chesanu, darling!" if is_te else f"I launched {app_name} for ya right away, darling!"
                    result.jarvis_response = f"{app_name} is up and running on Windows, sir."

            elif cap_type == CapabilityType.READ_SCREEN:
                out = cap_exec_result.output if isinstance(cap_exec_result.output, dict) else {}
                act_win = out.get("active_window") or "Desktop"
                extracted_text = out.get("extracted_text", "")
                snippet = extracted_text[:140]

                from actions.screen_reader import build_screen_research_query
                from actions.researcher import RapidResearcher

                user_q = intent.entities.query or ""
                research_q = build_screen_research_query(act_win, extracted_text, user_q)
                researcher = RapidResearcher(ai_provider=self.ai_provider)
                user_ctx = self.learner.get_llm_context_prompt()
                res_data = researcher.research(
                    topic=research_q,
                    context=extracted_text,
                    user_context_prompt=user_ctx,
                )
                findings = res_data.get("summary", "")
                source = res_data.get("source", "Analysis")
                out["research_query"] = research_q
                out["research_summary"] = findings
                out["research_source"] = source

                result.miss_minutes_response = (
                    f"'{act_win}' screen scan chesanu darling! Jarvis web lo '{research_q}' check chesi answer cheptaru choodu."
                    if is_te
                    else f"Got my eyes on '{act_win}', sugar! Hey Jarvis, what did you find on '{research_q}'?"
                )
                if findings and findings != f"{research_q} gurinchi research chesamu. Details online lo update ayyayi.":
                    result.jarvis_response = (
                        f"Looking at '{act_win}', Miss Minutes—here is what I found ({source}): {findings}"
                    )
                elif snippet:
                    result.jarvis_response = (
                        f"I've read '{act_win}', Miss Minutes. Visible text shows: '{snippet}'. Want me to open Google for '{research_q}', sir?"
                    )
                else:
                    result.jarvis_response = (
                        f"'{act_win}' is in focus, Miss Minutes, though there wasn't readable text to extract."
                    )

            elif cap_type == CapabilityType.RESEARCH_EXPLAIN:
                out = cap_exec_result.output if isinstance(cap_exec_result.output, dict) else {}
                sum_text = out.get("summary") or "Research analysis complete."
                result.miss_minutes_response = "Research analysis complete ayyindi darling!"
                result.jarvis_response = f"Here is what I verified, Miss Minutes: {sum_text}."

            elif cap_type == CapabilityType.OPEN_WEBSITE:
                web_target = intent.entities.target or "that website"
                result.miss_minutes_response = f"I opened up {web_target} in your browser, honey!"
                result.jarvis_response = f"Navigated cleanly to {web_target}, sir."

            elif cap_type == CapabilityType.SET_VOLUME:
                req_l = intent.entities.volume_level or "desired level"
                result.miss_minutes_response = f"Volume {req_l}% ki set chesanu, sugar!" if is_te else f"I adjusted your system volume to {req_l}%, sugar!"
                result.jarvis_response = f"Master volume locked at {req_l}%, sir."

            elif cap_type == CapabilityType.VOLUME_UP:
                result.miss_minutes_response = "Volume penchanu, darling!" if is_te else "I turned the volume up for ya, darling!"
                result.jarvis_response = "Raised the audio level slightly, sir."

            elif cap_type == CapabilityType.VOLUME_DOWN:
                result.miss_minutes_response = "Volume tagginchanu, sugar!" if is_te else "I turned the volume down for ya, sugar!"
                result.jarvis_response = "Lowered the audio level, sir."

            elif cap_type == CapabilityType.VOLUME_MUTE:
                result.miss_minutes_response = "Sound mute chesanu, sugar!" if is_te else "Sound has been muted for you, sugar!"
                result.jarvis_response = "Audio muted, sir. Peace and quiet restored."

            elif cap_type in (CapabilityType.MEDIA_PLAY_PAUSE, CapabilityType.MEDIA_NEXT, CapabilityType.MEDIA_PREVIOUS):
                result.miss_minutes_response = "Media command sent, darling!"
                result.jarvis_response = "Playback signal delivered, sir."

            else:
                result.miss_minutes_response = "All done, sugar! Jarvis and I got that taken care of for ya."
                result.jarvis_response = f"All squared away, Miss Minutes."

            # Record synchronized capability exchange in shared context
            self.context.add_message(AgentMessage(
                sender=AgentId.USER,
                recipient=AgentId.MISS_MINUTES,
                message_type=MessageType.CHAT,
                content=clean_input,
            ))
            self.context.add_message(AgentMessage(
                sender=AgentId.MISS_MINUTES,
                recipient=AgentId.USER,
                message_type=MessageType.CHAT,
                content=result.miss_minutes_response,
            ))
            if result.jarvis_response:
                self.context.add_message(AgentMessage(
                    sender=AgentId.JARVIS,
                    recipient=AgentId.USER,
                    message_type=MessageType.CHAT,
                    content=result.jarvis_response,
                ))
            
            # Post completion back to bus if Miss Minutes is registered
            if self.bus.get_agent(AgentId.MISS_MINUTES):
                try:
                    self.bus.dispatch(AgentMessage(
                        sender=AgentId.JARVIS,
                        recipient=AgentId.MISS_MINUTES,
                        message_type=MessageType.RESULT,
                        content=f"Execution successful for {cap_type.value}.",
                        metadata={"result": cap_exec_result.model_dump()},
                    ))
                except Exception as bus_err:
                    logger.debug("Bus dispatch skipped: %s", bus_err)

            # Synthesize TTS only when caller delegates speech to pipeline
            if speak:
                try:
                    self.voice_service.set_online(True)
                    result.tts_result = self.voice_service.speak_text(
                        result.miss_minutes_response,
                        agent_name="miss_minutes",
                        language="te" if is_te else "en",
                    )
                except Exception as exc:
                    logger.warning("TTS synthesis skipped: %s", exc)

        else:
            result.success = False
            result.error_message = cap_exec_result.error_message or "Capability execution failed."
            result.jarvis_response = f"Execution failed: {result.error_message}"
            result.miss_minutes_response = "I'm sorry sugar, but there was an issue executing that command on your computer."

        return result

    def _generate_jarvis_partner_line(
        self,
        miss_minutes_line: str,
        user_input: str,
        task_summary: str,
        is_te: bool,
        fallback: str,
    ) -> str:
        """
        Generates a human-characterized response from Jarvis reacting directly to
        Miss Minutes and the user, using the active AI provider when real LLM is available.
        """
        pid = getattr(self.ai_provider, "provider_id", "") if self.ai_provider else ""
        if (
            self.ai_provider
            and self.ai_provider.is_available()
            and pid not in ("", "mock", "resilient(mock)")
        ):
            try:
                from ai.provider import ModelConfig
                user_ctx = self.learner.get_llm_context_prompt()
                cfg = ModelConfig(
                    system_instruction=build_jarvis_prompt(user_ctx),
                    temperature=0.65,
                    max_tokens=160,
                )
                prompt = (
                    f"User said: \"{user_input}\"\n"
                    f"Miss Minutes replied: \"{miss_minutes_line}\"\n"
                    f"Context: {task_summary}\n"
                    f"Respond in 1-2 concise sentences as Jarvis—calm, warm toward Miss Minutes, "
                    f"dry British wit, and natural {'Telugu-English' if is_te else 'English'}."
                )
                resp = self.ai_provider.generate_response(prompt, config=cfg)
                if resp and resp.content and resp.content.strip():
                    return resp.content.strip()
            except Exception as exc:
                logger.debug("Jarvis partner generation fallback: %s", exc)
        return fallback

    def _map_intent_to_capability(self, intent: IntentType) -> Optional[CapabilityType]:
        """Maps high-level intent to approved typed capability."""
        mapping = {
            IntentType.PLAY_MEDIA: CapabilityType.PLAY_YOUTUBE,
            IntentType.OPEN_WEBSITE: CapabilityType.OPEN_WEBSITE,
            IntentType.OPEN_APP: CapabilityType.OPEN_APP,
            IntentType.SEARCH_WEB: CapabilityType.SEARCH_WEB,
            IntentType.GET_TIME: CapabilityType.GET_TIME,
            IntentType.GET_SYSTEM_STATUS: CapabilityType.GET_SYSTEM_STATUS,
            IntentType.GET_BATTERY_STATUS: CapabilityType.GET_BATTERY_STATUS,
            IntentType.GET_VOLUME: CapabilityType.GET_VOLUME,
            IntentType.SET_VOLUME: CapabilityType.SET_VOLUME,
            IntentType.VOLUME_UP: CapabilityType.VOLUME_UP,
            IntentType.VOLUME_DOWN: CapabilityType.VOLUME_DOWN,
            IntentType.VOLUME_MUTE: CapabilityType.VOLUME_MUTE,
            IntentType.MEDIA_PLAY_PAUSE: CapabilityType.MEDIA_PLAY_PAUSE,
            IntentType.READ_SCREEN: CapabilityType.READ_SCREEN,
            IntentType.RESEARCH_EXPLAIN: CapabilityType.RESEARCH_EXPLAIN,
        }
        return mapping.get(intent)
