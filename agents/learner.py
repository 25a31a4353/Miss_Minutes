"""
agents/learner.py - Adaptive Context & Language Learning Engine for Miss Minutes & Jarvis.

Enables Miss Minutes and Jarvis to:
1. Dynamically learn the user's speech habits, colloquialisms, and code-switched Telugu+English ("Tenglish") phrasing.
2. Track user preferences (language, response brevity), frequent entities, custom aliases, and deduplicated facts.
3. Learn from user corrections ("no I meant X", "X ante Y") and action execution outcomes so accuracy improves over time.
4. Inject the learned profile into LLM reasoning and system prompts so the assistants adapt to the user.
5. Persist learned context across desktop restarts in ~/.miss_minutes/learned_context.json (with graceful fallback).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TELUGU_UNICODE_PATTERN = re.compile(r"[\u0c00-\u0c7f]+")
WORD_PATTERN = re.compile(r"\b[a-zA-Z\u0c00-\u0c7f']+\b")

COMMON_TELUGU_WORDS = {
    "cheyyi", "chesi", "cheyyandi", "choodu", "choodandi", "paata", "paatalu",
    "ante", "enti", "naaku", "oka", "cheppu", "ivvu", "undhi", "undi", "ela",
    "pettuko", "pettandi", "aapu", "telusuko", "eppudu", "ippudu", "jarugutundi",
    "samacharam", "samayam", "penchu", "tagginchu", "vinipinchu", "teruvu", "kavali",
    "emiti", "entha", "aipoindi", "cheppandi", "pettu", "nuvvu", "evaru", "bagunnava",
    "namaskaram", "workload", "seconds", "lo", "darling", "sugar", "babu", "anna",
    "garu", "kudarledha", "kudurtunda", "ayindha", "inkenti", "ala", "ila", "mari",
}

_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "you", "are", "was", "have",
    "from", "hey", "minutes", "miss", "jarvis", "please", "can", "will", "what",
    "how", "when", "where", "why", "who", "its", "just", "now", "one", "some",
}

_ALIAS_PATTERN = re.compile(
    r"^\s*([a-zA-Z0-9_]{1,24})\s+(?:ante|means|=)\s+([a-zA-Z0-9_\s]{2,40})\s*[.!?\s]*$",
    re.IGNORECASE,
)


class ContextLearner:
    """
    Adaptive contextual learning engine.
    Continuously observes user interactions, learns facts/aliases/preferences/corrections,
    tracks capability reliability, and dynamically tunes prompts and intent resolution.
    """

    def __init__(self, persistence_path: Optional[Path] = None):
        if persistence_path is not None:
            self._path = Path(persistence_path)
            self._explicit_path = True
        else:
            data_dir = Path(os.environ.get("APP_DATA_DIR", Path.home() / ".miss_minutes"))
            self._path = data_dir / "learned_context.json"
            self._explicit_path = False

        # In-memory learning state
        self.vocabulary_counts: Counter[str] = Counter()
        self.general_word_counts: Counter[str] = Counter()
        self.preferred_language_mix: Dict[str, int] = {"te": 0, "en": 0, "te-en": 0}
        self.learned_facts: Dict[str, str] = {}
        self.custom_aliases: Dict[str, str] = {}
        self.frequent_apps: Counter[str] = Counter()
        self.intent_corrections: Dict[str, Dict[str, Optional[str]]] = {}
        self.action_outcomes: Dict[str, Dict[str, int]] = {}
        self.response_style: str = "balanced"  # balanced | concise | detailed
        self.interaction_count: int = 0
        self.last_updated: float = time.time()
        self._persistence_writable: bool = True

        self._load()

    def _load(self) -> None:
        """Loads learned context from persistent storage."""
        try:
            if not self._path.is_file():
                return
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.vocabulary_counts = Counter(data.get("vocabulary_counts", {}))
            self.general_word_counts = Counter(data.get("general_word_counts", {}))
            self.preferred_language_mix = data.get("preferred_language_mix", {"te": 0, "en": 0, "te-en": 0})
            self.learned_facts = data.get("learned_facts", {})
            self.custom_aliases = data.get("custom_aliases", {})
            self.frequent_apps = Counter(data.get("frequent_apps", {}))
            self.intent_corrections = data.get("intent_corrections", {})
            self.action_outcomes = data.get("action_outcomes", {})
            self.response_style = data.get("response_style", "balanced")
            self.interaction_count = data.get("interaction_count", 0)
            self.last_updated = data.get("last_updated", time.time())
            logger.info(
                "Loaded learned context (%d vocab tokens, %d facts, %d aliases, %d corrections)",
                len(self.vocabulary_counts),
                len(self.learned_facts),
                len(self.custom_aliases),
                len(self.intent_corrections),
            )
        except Exception as exc:
            self._persistence_writable = False
            logger.debug("Could not read learned context from %s: %s", self._path, exc)

    def save(self) -> None:
        """Persists current learned context to disk."""
        if not self._persistence_writable and not self._explicit_path:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "vocabulary_counts": dict(self.vocabulary_counts.most_common(200)),
                "general_word_counts": dict(self.general_word_counts.most_common(200)),
                "preferred_language_mix": self.preferred_language_mix,
                "learned_facts": self.learned_facts,
                "custom_aliases": self.custom_aliases,
                "frequent_apps": dict(self.frequent_apps.most_common(50)),
                "intent_corrections": self.intent_corrections,
                "action_outcomes": self.action_outcomes,
                "response_style": self.response_style,
                "interaction_count": self.interaction_count,
                "last_updated": time.time(),
            }
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            self._persistence_writable = False
            logger.debug("Could not persist learned context to %s: %s", self._path, exc)

    def _add_unique_fact(self, fact_text: str) -> bool:
        """Stores a fact if not already present (case-insensitive deduplication)."""
        clean_fact = fact_text.strip(" .")
        if not clean_fact:
            return False
        norm = clean_fact.lower()
        for existing in self.learned_facts.values():
            if existing.strip().lower() == norm:
                return False
        idx = 1
        while f"fact_{idx}" in self.learned_facts:
            idx += 1
        self.learned_facts[f"fact_{idx}"] = clean_fact
        return True

    def detect_teaching_signal(self, user_utterance: str) -> Optional[Tuple[str, str]]:
        """
        Detects if an utterance is explicitly teaching the assistant something
        (an alias, name, preference, fact, or style preference).
        Returns (signal_type, confirmation_message) or None.
        """
        raw = user_utterance.strip()
        lower = raw.lower()

        # 1. Explicit alias teaching: "wa ante whatsapp", "yt means youtube"
        # Skip common questions like "quantum computing ante enti"
        alias_match = _ALIAS_PATTERN.match(raw)
        if alias_match:
            alias, target = alias_match.groups()
            alias_l = alias.lower().strip()
            target_clean = target.strip()
            if target_clean.lower() not in ("enti", "emiti", "what", "who", "entha"):
                self.custom_aliases[alias_l] = target_clean.lower()
                self.save()
                return ("alias", f"Got it! I learned that '{alias_l}' means '{target_clean}'.")

        # 2. Style preference updates
        if any(p in lower for p in ("be brief", "keep it short", "short ga cheppu", "short answers")):
            self.response_style = "concise"
            self.save()
            return ("style", "Noted! I'll keep my replies short and snappy.")
        if any(p in lower for p in ("explain in detail", "detail ga cheppu", "more detail")):
            self.response_style = "detailed"
            self.save()
            return ("style", "Got it! I'll give fuller, detailed explanations.")

        # 3. Name learning
        for marker in ("naa peru ", "my name is ", "call me "):
            if marker in lower:
                after = raw[lower.index(marker) + len(marker):].strip()
                if after:
                    name = re.sub(r"[^\w\u0c00-\u0c7f'-]", "", after.split()[0])
                    if name:
                        self.learned_facts["user_name"] = name
                        self.save()
                        return ("fact", f"Nice to remember, {name}! I've saved your name.")

        # 4. Explicit fact memory: "remember ...", "gurthupettuko ..."
        for marker in ("gurthupettuko ", "remember that ", "remember "):
            if lower.startswith(marker) or f" {marker}" in lower:
                fact = raw[lower.index(marker) + len(marker):].strip()
                if fact:
                    self._add_unique_fact(fact)
                    self.save()
                    return ("fact", f"Saved to memory: '{fact}'.")

        return None

    def learn_from_interaction(
        self,
        user_utterance: str,
        detected_language: str = "te-en",
        executed_app: Optional[str] = None,
    ) -> Optional[Tuple[str, str]]:
        """
        Extracts vocabulary, patterns, facts, aliases, and updates user profile statistics.
        Returns an optional teaching signal tuple if the utterance explicitly taught a fact/alias.
        """
        raw = user_utterance.strip()
        if not raw:
            return None

        self.interaction_count += 1
        lang_key = detected_language if detected_language in self.preferred_language_mix else "te-en"
        self.preferred_language_mix[lang_key] = self.preferred_language_mix.get(lang_key, 0) + 1

        if executed_app:
            self.frequent_apps[executed_app.lower()] += 1

        # Tokenize and track Telugu / Tenglish + meaningful general vocabulary
        tokens = [w.lower() for w in WORD_PATTERN.findall(raw)]
        for token in tokens:
            if len(token) > 1 and (token in COMMON_TELUGU_WORDS or TELUGU_UNICODE_PATTERN.search(token)):
                self.vocabulary_counts[token] += 1
            elif len(token) > 2 and token not in _STOPWORDS:
                self.general_word_counts[token] += 1

        teaching_signal = self.detect_teaching_signal(raw)

        # Also support inline "X ante Y" inside longer sentences if not already matched
        if teaching_signal is None:
            inline_alias = re.search(r"\b(\w+)\s+ante\s+(\w+)\b", raw.lower())
            if inline_alias:
                alias, real = inline_alias.groups()
                if real not in ("enti", "emiti", "entha", "what"):
                    self.custom_aliases[alias] = real
                    self.save()

        self.last_updated = time.time()

        # Persist periodically even for ordinary turns
        if teaching_signal is None and self.interaction_count % 3 == 0:
            self.save()

        return teaching_signal

    def learn_correction(
        self,
        utterance: str,
        expected_intent: str,
        target: Optional[str] = None,
        query: Optional[str] = None,
    ) -> None:
        """
        Records a user correction so the parser learns the intended mapping for
        this phrasing (and normalized key) immediately and persistently.
        """
        key = self._normalize_phrase_key(utterance)
        if not key:
            return
        self.intent_corrections[key] = {
            "intent": expected_intent,
            "target": target,
            "query": query,
        }
        self.save()

    def lookup_learned_intent(self, utterance: str) -> Optional[Dict[str, Optional[str]]]:
        """Returns a previously learned correction override if the utterance matches."""
        key = self._normalize_phrase_key(utterance)
        return self.intent_corrections.get(key)

    def record_action_outcome(self, capability_or_intent: str, success: bool, target: Optional[str] = None) -> None:
        """Tracks real execution success/failure counts to measure reliability."""
        key = f"{capability_or_intent}:{target}" if target else capability_or_intent
        entry = self.action_outcomes.setdefault(key, {"success": 0, "failure": 0})
        if success:
            entry["success"] += 1
        else:
            entry["failure"] += 1
        self.save()

    def get_performance_summary(self) -> Dict[str, Any]:
        """Returns a summary of observed capability reliability and user adaptation."""
        total_ok = sum(v.get("success", 0) for v in self.action_outcomes.values())
        total_fail = sum(v.get("failure", 0) for v in self.action_outcomes.values())
        total = total_ok + total_fail
        return {
            "interactions": self.interaction_count,
            "dominant_language": self.get_dominant_language(),
            "response_style": self.response_style,
            "learned_facts": len(self.learned_facts),
            "custom_aliases": len(self.custom_aliases),
            "learned_corrections": len(self.intent_corrections),
            "actions_executed": total,
            "action_success_rate": round(total_ok / total, 4) if total else 1.0,
        }

    @staticmethod
    def _normalize_phrase_key(utterance: str) -> str:
        cleaned = re.sub(r"[^\w\s\u0c00-\u0c7f]", " ", utterance.lower())
        return " ".join(cleaned.split())

    def register_custom_alias(self, alias: str, target: str) -> None:
        """Explicitly registers a user shortcut or nickname."""
        self.custom_aliases[alias.lower().strip()] = target.lower().strip()
        self.save()

    def resolve_alias(self, name: str) -> str:
        """Resolves a user shortcut to its target if registered."""
        return self.custom_aliases.get(name.lower().strip(), name)

    def resolve_utterance_aliases(self, utterance: str) -> str:
        """
        Expands any learned custom aliases inside a command utterance BEFORE intent parsing
        (skipping explicit alias-teaching statements like 'wa ante whatsapp').
        """
        if not self.custom_aliases:
            return utterance
        if _ALIAS_PATTERN.match(utterance):
            return utterance

        expanded = utterance
        # Replace longest aliases first using whole-word boundaries
        for alias in sorted(self.custom_aliases.keys(), key=len, reverse=True):
            target = self.custom_aliases[alias]
            expanded = re.sub(rf"\b{re.escape(alias)}\b", target, expanded, flags=re.IGNORECASE)
        return expanded

    def get_top_vocabulary(self, limit: int = 15) -> List[str]:
        """Returns the user's most frequently spoken Telugu and Tenglish words."""
        return [word for word, _ in self.vocabulary_counts.most_common(limit)]

    def get_dominant_language(self) -> str:
        """Determines the user's most frequent language mode."""
        if not self.preferred_language_mix or sum(self.preferred_language_mix.values()) == 0:
            return "te-en"
        return max(self.preferred_language_mix, key=self.preferred_language_mix.get)

    def get_llm_context_prompt(self) -> str:
        """
        Builds a rich, adaptive context injection block to insert into LLM system prompts.
        This guides Miss Minutes & Jarvis to naturally match the user's language, facts, and style.
        """
        dom_lang = self.get_dominant_language()
        lang_desc = {
            "en": "English",
            "te": "Telugu",
            "te-en": "Telugu + English code-switching (Tenglish)",
        }.get(dom_lang, "Telugu + English code-switching (Tenglish)")

        top_words = self.get_top_vocabulary(12)
        top_general = [w for w, _ in self.general_word_counts.most_common(8)]
        top_apps = [app for app, _ in self.frequent_apps.most_common(5)]

        lines = [
            "--- USER ADAPTIVE LINGUISTIC PROFILE & CONTEXT ---",
            f"- Observed Primary Communication Mode: {lang_desc}.",
            f"- Preferred Response Style: {self.response_style}.",
        ]

        if top_words:
            lines.append(f"- User's Frequently Spoken Telugu/Tenglish Vocabulary: {', '.join(top_words)}.")
        if top_general:
            lines.append(f"- Frequent User Topics/Terms: {', '.join(top_general)}.")

        if self.learned_facts:
            facts_str = "; ".join(f"{k}: {v}" for k, v in self.learned_facts.items())
            lines.append(f"- Learned User Facts & Preferences: {facts_str}.")

        if self.custom_aliases:
            aliases_str = ", ".join(f"{k}->{v}" for k, v in list(self.custom_aliases.items())[:10])
            lines.append(f"- Learned User Shortcuts/Aliases: {aliases_str}.")

        if top_apps:
            lines.append(f"- Frequently Used Applications: {', '.join(top_apps)}.")

        if dom_lang == "en":
            lines.append("- Instruction: Match the user's English phrasing naturally and concisely.")
        else:
            lines.append("- Instruction: Mirror the user's language (English, Telugu, or natural Tenglish) cleanly without forced translation.")
        lines.append("--------------------------------------------------")

        return "\n".join(lines)
