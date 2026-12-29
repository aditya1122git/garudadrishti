"""Local multilingual sentiment with Gemini target-stance verification."""
import asyncio
import html
from hashlib import sha256
import math
import re
import threading
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import config


class Result(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sentiment: Literal['positive', 'negative', 'neutral', 'mixed']
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=300)
    model_used: str = ''
    hf_label: Literal['positive', 'negative', 'neutral', 'mixed'] | None = None
    hf_confidence: float | None = None
    language: Literal['hi', 'en', 'hinglish'] = 'en'
    targets: list[str] = Field(default_factory=list)
    pending: bool = False
    review_required: bool = False
    requires_gemini: bool = False


def preprocess(text: str) -> str:
    """Normalize social text using the Cardiff model-card conventions."""
    text = html.unescape(text)
    text = re.sub(r'https?://\S+', 'http', text)
    text = re.sub(r'(?<!\w)@\w+', '@user', text)
    # Hashtags aid target detection but can distort the base tone model.
    text = re.sub(r'#\S+', '', text)
    text = re.sub(r'[\s\u200b\u200c\u200d\ufeff]+', ' ', text).strip()
    return text[:400]


_TARGET_PATTERN = re.compile(
    r'samrat\s*(?:choudhary|chaudhary)|\u0938\u092e\u094d\u0930\u093e\u091f\s*\u091a\u094c\u0927\u0930\u0940|'
    r'(?:bihar\s*bjp|bjp\s*bihar|bjp4bihar|(?:bihar\s+)?bharatiya\s+janata\s+party(?:\s+bihar)?)|'
    r'(?:\u092c\u093f\u0939\u093e\u0930\s*\u092d\u093e\u091c\u092a\u093e|\u092d\u093e\u091c\u092a\u093e\s*\u092c\u093f\u0939\u093e\u0930)|'
    r'(?:bihar\s*(?:government|govt)|government\s+of\s+bihar|\u092c\u093f\u0939\u093e\u0930\s*\u0938\u0930\u0915\u093e\u0930)', re.IGNORECASE,
)
_TARGET_HASHTAG_PATTERN = re.compile(
    r'#(?:samrat_?(?:choudhary|chaudhary)|bihar_?bjp|bjp4bihar|'
    r'bihar_?(?:government|govt)|\u0938\u092e\u094d\u0930\u093e\u091f\u091a\u094c\u0927\u0930\u0940|'
    r'\u092c\u093f\u0939\u093e\u0930\u092d\u093e\u091c\u092a\u093e|\u092c\u093f\u0939\u093e\u0930\u0938\u0930\u0915\u093e\u0930)', re.IGNORECASE,
)
_ATTRIBUTION_RISK_PATTERN = re.compile(
    r'\b(?:said|says|asks|questioned|blamed|accused|attacked|criticised|criticized|'
    r'against|vs\.?|slams?|reacts?|statement)\b|'
    r'\u0915\u0939\u093e|\u092c\u094b\u0932\u0947|\u092c\u092f\u093e\u0928|\u0906\u0930\u094b\u092a|'
    r'\u092d\u0921\u093c\u0915\u0947|\u092d\u0921\u0915\u0947|\u0938\u0935\u093e\u0932|'
    r'\u0939\u092e\u0932\u093e|\u0928\u093f\u0936\u093e\u0928\u093e|\u0935\u093f\u0930\u094b\u0927|'
    r'\u0916\u093f\u0932\u093e\u092b|\u091a\u0941\u092a\s+\u0915\u094d\u092f\u094b\u0902|'
    r'\b(?:rjd|jdu|jd\(u\)|congress|modi|nitish|lalu|tejashwi)\b|'
    r'\u091c\u0928\s*\u0938\u0941\u0930\u093e\u091c|\u092a\u094d\u0930\u0936\u093e\u0902\u0924\s*\u0915\u093f\u0936\u094b\u0930|\u0915\u093e\u0902\u0917\u094d\u0930\u0947\u0938|'
    r'\u092e\u094b\u0926\u0940|\u0936\u093e\u0939|\u0928\u0940\u0924\u0940\u0936|'
    r'\u0932\u093e\u0932\u0942|\u0924\u0947\u091c\u0938\u094d\u0935\u0940|\u0905\u0936\u094b\u0915\s*\u091a\u094c\u0927\u0930\u0940',
    re.IGNORECASE,
)

_TARGET_COMPASSION_PATTERN = re.compile(
    r'(?:samrat\s*(?:choudhary|chaudhary)|\u0938\u092e\u094d\u0930\u093e\u091f\s*\u091a\u094c\u0927\u0930\u0940|'
    r'bihar\s*(?:government|govt)|government\s+of\s+bihar|\u092c\u093f\u0939\u093e\u0930\s*\u0938\u0930\u0915\u093e\u0930)'
    r'.{0,140}?(?:express(?:ed|es)?\s+(?:grief|sorrow|condolences)|offered?\s+condolences|paid\s+tribute|'
    r'\u091c\u0924\u093e\u092f\u093e\s+(?:\u0926\u0941\u0916|\u0936\u094b\u0915)|'
    r'(?:\u0926\u0941\u0916|\u0936\u094b\u0915)\s+\u091c\u0924\u093e\u092f\u093e|'
    r'\u0936\u094b\u0915\s+\u0935\u094d\u092f\u0915\u094d\u0924\s+\u0915\u093f\u092f\u093e|'
    r'\u0938\u0902\u0935\u0947\u0926\u0928\u093e(?:\u090f\u0902|\u092f\u0947\u0902)?\s+\u0935\u094d\u092f\u0915\u094d\u0924\s+\u0915\u0940|'
    r'\u0936\u094d\u0930\u0926\u094d\u0927\u093e\u0902\u091c\u0932\u093f\s+(?:\u0926\u0940|\u0905\u0930\u094d\u092a\u093f\u0924\s+\u0915\u0940))',
    re.IGNORECASE | re.DOTALL,
)
_COMPASSION_CRITICISM_PATTERN = re.compile(
    r'\b(?:but|however|fake|insincere|hypocri\w*|mock\w*|critic\w*)\b|'
    r'\u0932\u0947\u0915\u093f\u0928|\u092e\u0917\u0930|\u092a\u0930\u0902\u0924\u0941|\u0922\u094b\u0902\u0917|\u0926\u093f\u0916\u093e\u0935\u093e|\u0928\u093e\u091f\u0915',
    re.IGNORECASE,
)

_DIRECT_TARGET_CRITICISM_PATTERN = re.compile(
    r'(?:अब\s+भरो|फिर\s+भरो).{0,50}(?:बिजली\s*)?बिल|'
    r'(?:125\s*(?:यूनिट|unit).{0,45}(?:छोड़|वापस|खत्म|बंद))|'
    r'(?:भ्रष्ट\s+सरकार|अनपढ़\s+मुख्यमंत्री|सरकार\s+नाकाम|मुख्यमंत्री\s+विफल)|'
    r'(?:काम\s+खत्म|सवालों?\s+के\s+घेरे|के\s+खिलाफ\s+मोर्चा|'
    r'जादू[!！?？]?).{0,80}(?:सम्राट|मुख्यमंत्री|सरकार)|'
    r'(?:samrat\s*(?:choudhary|chaudhary)).{0,80}(?:mock|fail|critici|question|bill)',
    re.IGNORECASE | re.DOTALL,
)

_BIHAR_PUBLIC_NEGATIVE = re.compile(
    r'नकली\s*खाद.{0,80}(?:परेशान|बर्बाद|नुकसान)|'
    r'शराब\s*तस्करों\s*का\s*आतंक|घूसखोर\s*(?:दारोगा|दरोगा)|'
    r'रिश्वत\s*लेते.{0,60}(?:गिरफ्तार|गिरफ्तारी)|सुरक्षा\s*में\s*(?:बड़ी\s*)?चूक|'
    r'नीतिगत\s*चूक|स्वच्छ\s*बिहार\s*अभियान\s*फेल|'
    r'स्मार्ट\s*मीटर.{0,80}झटका|अन्याय\s*है|कुछ\s*काम\s*भी\s*कीजिए|'
    r'बोलती\s*बंद|स्कूल.{0,75}(?:झाड़-फूंक|झाड़फूंक)|'
    r'police.{0,30}(?:bribery|corruption|attacked)|(?:school|headmaster).{0,100}exorcism',
    re.I,
)
_VIGILANCE_RESPONSE = re.compile(r'निगरानी\s*(?:का\s*(?:एक्शन|ऐक्शन)|टीम\s*की\s*कार्रवाई)')
_BIHAR_REVIEW_CUES = re.compile(
    r'भ्रष्टाचार|घोटाला|ठगी|फसल.{0,25}(?:नुकसान|बर्बाद)|'
    r'लाभार्थी|राहत\s*मिली|उपलब्धि|\b(?:corruption|scam|hardship|achievement)\b', re.I,
)
_BIHAR_PUBLIC_POSITIVE = re.compile(
    r'(?:मुफ्त|मुफ़्त|फ्री)\s*(?:इलाज|कोचिंग)|100%\s*तक\s*छूट|'
    r'जाम\s*से\s*मिलेगी\s*मुक्ति|सफर\s*होगा\s*आसान|'
    r'जीते?\s*रजत\s*पदक|राष्ट्रीय\s*पहचान\s*दिलाने|'
    r'निवेश\s*करेगी|मिलेगा\s*फायदा|ऑपरेशन\s*की\s*सुविधा|'
    r'लंगर\s*में\s*की\s*सेवा|कानून\s*का\s*राज\s*चलेगा',
    re.I,
)


def bihar_neutral_review(text: str, platform: str) -> tuple[str, str] | None:
    """Use clear public-impact cues on the headline or lead, not on boilerplate."""
    lead = text.strip().splitlines()[0][:400].split(' | ', 1)[0].strip() if text.strip() else ''
    if not lead:
        return None
    if platform != 'news' and not (detect_targets(lead) or re.search(r'bihar|बिहार', lead, re.I)):
        return None
    # A denial or an explicit question about a benefit is not evidence of success.
    positive = _BIHAR_PUBLIC_POSITIVE.search(lead)
    if positive and (re.search(r'[?？]|(?:^|\s)नहीं(?:\s|$)|\bnot\b', lead, re.I)):
        positive = None
    negative = _BIHAR_PUBLIC_NEGATIVE.search(lead)
    if negative and _VIGILANCE_RESPONSE.search(lead):
        return 'mixed', 'The headline foregrounds both corruption and a successful vigilance response.'
    if positive and negative:
        return None
    if negative:
        return 'negative', 'The headline reports direct criticism, misconduct, or a public-safety or service failure.'
    if positive:
        return 'positive', 'The headline reports a concrete public benefit, improvement, or achievement.'
    return None


def correction_text_key(text: str) -> str:
    normalized = re.sub(r'https?://\S+', '', html.unescape(text)).casefold()
    normalized = ' '.join(normalized.split())
    return sha256(normalized.encode()).hexdigest() if normalized else ''

_ROMAN_HINDI = {
    'aaj', 'ab', 'accha', 'achha', 'bahut', 'bas', 'bhai', 'bihar', 'hai',
    'hain', 'hoga', 'ka', 'ke', 'ki', 'ko', 'kya', 'mein', 'mera', 'nahi',
    'nhi', 'par', 'se', 'sahi', 'vote', 'wala', 'wali', 'ye', 'yeh',
}


def detect_language(text: str) -> Literal['hi', 'en', 'hinglish']:
    devanagari = len(re.findall(r'[\u0900-\u097f]', text))
    latin_words = re.findall(r"[a-zA-Z']+", text.lower())
    if devanagari:
        return 'hinglish' if latin_words else 'hi'
    hindi_hits = sum(word in _ROMAN_HINDI for word in latin_words)
    return 'hinglish' if hindi_hits >= 2 else 'en'


def detect_targets(text: str) -> list[str]:
    targets = []
    if re.search(r'samrat\s*(?:choudhary|chaudhary)|\u0938\u092e\u094d\u0930\u093e\u091f\s*\u091a\u094c\u0927\u0930\u0940|'
                 r'#samrat_?(?:choudhary|chaudhary)|#\u0938\u092e\u094d\u0930\u093e\u091f\u091a\u094c\u0927\u0930\u0940', text, re.I):
        targets.append('samrat_choudhary')
    if re.search(r'bihar\s*bjp|bjp\s*bihar|bjp4bihar|(?:bihar\s+)?bharatiya\s+janata\s+party(?:\s+bihar)?|'
                 r'\u092c\u093f\u0939\u093e\u0930\s*\u092d\u093e\u091c\u092a\u093e|\u092d\u093e\u091c\u092a\u093e\s*\u092c\u093f\u0939\u093e\u0930|'
                 r'#bihar_?bjp|#bjp4bihar|#\u092c\u093f\u0939\u093e\u0930\u092d\u093e\u091c\u092a\u093e', text, re.I):
        targets.append('bihar_bjp')
    if re.search(r'bihar\s*(?:government|govt)|government\s+of\s+bihar|\u092c\u093f\u0939\u093e\u0930\s*\u0938\u0930\u0915\u093e\u0930|'
                 r'#bihar_?(?:government|govt)|#\u092c\u093f\u0939\u093e\u0930\u0938\u0930\u0915\u093e\u0930', text, re.I):
        targets.append('bihar_government')
    if re.search(r'(?:bihar|बिहार).{0,40}(?:\bnda\b|एनडीए)|'
                 r'(?:\bnda\b|एनडीए).{0,40}(?:bihar|बिहार)|#(?:biharnda|ndabihar)\b', text, re.I):
        targets.append('bihar_nda')
    return targets


def apply_target_context(text: str, result: Result, verifier_gate: float = 0.80) -> Result:
    """Preserve clear framing and flag ambiguous attribution for verification."""
    result.language = detect_language(text)
    result.targets = detect_targets(text)
    without_hashtags = re.sub(r'#\S+', '', text)
    if (_TARGET_COMPASSION_PATTERN.search(without_hashtags)
            and not _COMPASSION_CRITICISM_PATTERN.search(without_hashtags)):
        result.sentiment = 'positive'
        result.confidence = .90
        result.reason = (
            'Tracked target is favorably framed through a clear condolence or tribute action.'
        )
        return result
    target_only_in_hashtag = (
        bool(_TARGET_HASHTAG_PATTERN.search(text))
        and not _TARGET_PATTERN.search(without_hashtags)
    )
    attribution_risk = bool(_ATTRIBUTION_RISK_PATTERN.search(without_hashtags))
    if (result.sentiment == 'neutral' and result.targets
            and _DIRECT_TARGET_CRITICISM_PATTERN.search(without_hashtags)):
        result.sentiment = 'negative'
        result.confidence = max(result.confidence, .88)
        result.reason = 'Direct mockery or policy criticism of a tracked target.'
        return result
    needs_target_verification = result.sentiment != 'neutral' and (target_only_in_hashtag or attribution_risk)
    if needs_target_verification:
        result.confidence = min(result.confidence, max(0, verifier_gate - 0.01))
        result.reason = 'Overall tone detected, but sentiment target is ambiguous; Gemini verification required.'
    return result


def result_from_scores(labels, scores, truncated=False, raw_text=''):
    labels = [str(label).lower() for label in labels]
    if len(labels) != 3 or set(labels) != {'negative', 'neutral', 'positive'}:
        raise ValueError('Model must expose named negative, neutral and positive labels')
    if len(scores) != 3 or any(not math.isfinite(s) or not 0 <= s <= 1 for s in scores):
        raise ValueError('Invalid model probabilities')
    if abs(sum(scores) - 1) > .001:
        raise ValueError('Model probabilities must sum to one')
    index = max(range(3), key=lambda i: scores[i])
    label, confidence = labels[index], scores[index]
    note = 'Overall text sentiment; target attribution is checked separately.'
    if confidence < .8:
        note += ' Low model confidence; Gemini verification required.'
    if truncated:
        note += ' Long post truncated; review full text.'
    return Result(sentiment=label, confidence=confidence, reason=note[:300])


class Classifier:
    def __init__(self, settings=None):
        self.settings = settings or config()
        self._tokenizer = self._model = None
        self._lock = threading.Lock()
        self.status = 'pending'
        self.error = None
        self._gemini = None

    @property
    def provenance(self):
        return f'{self.settings.hf_model}@{self.settings.hf_revision}'

    def _load(self):
        if self._model is not None:
            return
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
        c = self.settings
        torch.set_num_threads(c.hf_cpu_threads)
        options = dict(revision=c.hf_revision, cache_dir=c.hf_cache_dir,
                       token=c.hf_token or False, local_files_only=c.hf_local_files_only,
                       trust_remote_code=False)
        tokenizer = AutoTokenizer.from_pretrained(c.hf_model, **options)
        model = AutoModelForSequenceClassification.from_pretrained(
            c.hf_model, weights_only=True, **options,
        )
        labels = [model.config.id2label[i] for i in range(model.config.num_labels)]
        result_from_scores(labels, [1 / 3] * 3)
        model.to(c.hf_device)
        model.eval()
        self._labels = labels
        self._tokenizer, self._model = tokenizer, model

    def _run(self, texts):
        with self._lock:
            self._load()
            import torch
            c = self.settings
            results = []
            for offset in range(0, len(texts), c.hf_batch_size):
                originals = texts[offset:offset + c.hf_batch_size]
                batch = [preprocess(t) for t in originals]
                raw = self._tokenizer(batch, truncation=False, add_special_tokens=True)
                truncated = [len(ids) > c.hf_max_length for ids in raw['input_ids']]
                tokens = self._tokenizer(batch, padding=True, truncation=True,
                                         max_length=c.hf_max_length, return_tensors='pt')
                tokens = {k: v.to(c.hf_device) for k, v in tokens.items()}
                with torch.inference_mode():
                    scores = self._model(**tokens).logits.softmax(dim=-1).cpu().tolist()
                if len(scores) != len(batch):
                    raise ValueError('Classification array length mismatch')
                for row, cut, cleaned, original in zip(
                        scores, truncated, batch, originals, strict=True):
                    result = result_from_scores(self._labels, row, cut, cleaned)
                    result.hf_label = result.sentiment
                    result.hf_confidence = result.confidence
                    result = apply_target_context(
                        original, result, c.hf_confidence_threshold,
                    )
                    # Review ambiguous Bihar impact cues without sending every neutral to Gemini.
                    lead = original.strip().splitlines()[0][:400]
                    result.requires_gemini = result.hf_label == 'negative' or (
                        result.sentiment == 'neutral'
                        and bool(result.targets or re.search(r'bihar|बिहार|पटना|patna', lead, re.I))
                        and bool(_BIHAR_REVIEW_CUES.search(lead))
                        and bihar_neutral_review(lead, 'news') is None
                    )
                    results.append(result)
            return results

    async def classify(self, texts):
        if not texts:
            return []
        if any(not isinstance(t, str) or not t.strip() for t in texts):
            raise ValueError('Post text must be nonempty')
        self.status, self.error = 'loading', None
        try:
            results = await asyncio.to_thread(self._run, texts)
            if len(results) != len(texts):
                raise ValueError('Classification array length mismatch')
            results = [Result.model_validate(r) for r in results]
            for result in results:
                result.model_used = self.provenance
                if result.hf_label is None:
                    result.hf_label = result.sentiment
                if result.hf_confidence is None:
                    result.hf_confidence = result.confidence
            verify = [i for i, result in enumerate(results)
                      if result.requires_gemini or (result.hf_label != 'neutral'
                          and (result.sentiment == 'negative'
                               or result.confidence < self.settings.hf_confidence_threshold))]
            if verify:
                from .gemini_fallback import GeminiFallback
                if self._gemini is None:
                    self._gemini = GeminiFallback(self.settings)
                refined = await self._gemini.classify([texts[i] for i in verify])
                for index, fallback in zip(verify, refined, strict=True):
                    if fallback is None:
                        results[index].pending = True
                        results[index].review_required = True
                    else:
                        fallback.model_used = 'gemini/' + self.settings.gemini_model
                        fallback.hf_label = results[index].hf_label
                        fallback.hf_confidence = results[index].hf_confidence
                        fallback.language = results[index].language
                        fallback.targets = results[index].targets
                        fallback.review_required = fallback.confidence < self.settings.hf_confidence_threshold
                        results[index] = fallback
            self.status = 'partial' if any(r.pending for r in results) else 'live'
            self.error = ((getattr(self._gemini, 'last_error', None) or
                           'Gemini fallback unavailable; low-confidence posts remain pending.')
                          if self.status == 'partial' else None)
            return results
        except Exception:
            self.status = 'unavailable'
            self.error = 'Local model unavailable; check model cache, dependencies and memory. Posts remain pending.'
            raise


@lru_cache
def classifier():
    return Classifier()


def classifier_status():
    c = config()
    engine = classifier()
    status = 'demo' if c.seed_mock_data else ('ready' if engine.status == 'pending' else engine.status)
    return {
        'provider': 'Hugging Face screening + Gemini Bihar sentiment verifier',
        'status': status,
        'model': c.hf_model,
        'revision': c.hf_revision,
        'threshold': c.hf_confidence_threshold,
        'fallback_model': c.gemini_model,
        'fallback_configured': bool(c.gemini_api_key),
        'error': None if c.seed_mock_data else engine.error,
    }
