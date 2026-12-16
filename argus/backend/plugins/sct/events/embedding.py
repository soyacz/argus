import hashlib
import logging
import os
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import onnxruntime as ort
import requests
from tokenizers import Tokenizer

from argus.backend.plugins.sct.events.normalizer import normalize

LOGGER = logging.getLogger(__name__)

# Maximum cosine distance between two events with one fingerprint for them to be duplicates.
DUPLICATE_DISTANCE_THRESHOLD = 0.05


class EmbeddingModelError(Exception):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cosine(x: np.ndarray, y: np.ndarray) -> float:
    return float(1.0 - np.dot(x, y) / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-30))


class BgeSmallEnEmbeddingModel:
    """
    Compact English text embedding model by BAAI, released Sep 2023.
    Trained on large-scale paired data with RetroMAE and contrastive learning.
    Produces high-quality 384-dim embeddings, optimized for efficiency in semantic search, classification, and clustering.
    """

    MODEL_NAME: str = "bge-small-en-v1.5"
    DOWNLOAD_PATH: Path = Path.home() / ".cache" / "chroma" / "onnx_models" / MODEL_NAME
    EXTRACTED_FOLDER_NAME: str = "onnx"
    ARCHIVE_FILENAME: str = "onnx.tar.gz"
    MODEL_DOWNLOAD_URL: str = (
        "https://scylla-qa-public.s3.us-east-1.amazonaws.com/ArgusAI/bge-small-en-v1.5/onnx.tar.gz"
    )
    _MODEL_SHA256: str = "e7d1743b0c08f55c687cff6af696683398682f9ab4fb3cad1be644ee5553a72d"
    MAX_TOKENS: int = 256
    BATCH_SIZE: int = 32
    DOWNLOAD_ATTEMPTS: int = 3
    RETRY_AFTER: float = 300.0

    def __init__(self) -> None:
        self._tokenizer: Tokenizer | None = None
        self._session: ort.InferenceSession | None = None
        self._failed_at: float | None = None

    def __call__(self, texts: list[str]) -> list[np.ndarray]:
        self.load()
        vectors = []
        for start in range(0, len(texts), self.BATCH_SIZE):
            vectors.extend(self._embed_batch(texts[start : start + self.BATCH_SIZE]))
        return vectors

    def load(self) -> None:
        """Load the model once. After a failure, raise at once until RETRY_AFTER has passed, so a
        missing model does not cost every event a full download attempt."""
        if self._session is not None:
            return
        cooling_down = self._failed_at is not None and time.monotonic() - self._failed_at < self.RETRY_AFTER
        if cooling_down and not self._is_extracted():
            raise EmbeddingModelError(f"{self.MODEL_NAME} is unavailable after a failed load; retrying later")
        try:
            self._load()
        except Exception:
            self._failed_at = time.monotonic()
            raise
        self._failed_at = None

    def _load(self) -> None:
        model_dir = self.DOWNLOAD_PATH / self.EXTRACTED_FOLDER_NAME
        if not self._is_extracted():
            self._extract_archive()

        tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=self.MAX_TOKENS)
        tokenizer.enable_padding(pad_id=0, pad_token="[PAD]", length=self.MAX_TOKENS)

        options = ort.SessionOptions()
        options.log_severity_level = 3
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._session = ort.InferenceSession(
            str(model_dir / "model.onnx"), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self._tokenizer = tokenizer

    def _is_extracted(self) -> bool:
        model_dir = self.DOWNLOAD_PATH / self.EXTRACTED_FOLDER_NAME
        return (model_dir / "model.onnx").exists() and (model_dir / "tokenizer.json").exists()

    def _has_archive(self, archive: Path) -> bool:
        return archive.exists() and _sha256(archive) == self._MODEL_SHA256

    def _extract_archive(self) -> None:
        archive = self.DOWNLOAD_PATH / self.ARCHIVE_FILENAME
        if not self._has_archive(archive):
            self._download(archive)
        staging = Path(tempfile.mkdtemp(dir=self.DOWNLOAD_PATH, prefix=".extract-"))
        try:
            with tarfile.open(archive, "r:gz") as tar:
                tar.extractall(staging, filter="data")
            target = self.DOWNLOAD_PATH / self.EXTRACTED_FOLDER_NAME
            try:
                os.rename(staging / self.EXTRACTED_FOLDER_NAME, target)
            except OSError:
                if self._is_extracted():
                    LOGGER.info("Another process extracted %s first", self.MODEL_NAME)
                else:
                    LOGGER.warning("Replacing the incomplete model directory %s", target)
                    shutil.rmtree(target, ignore_errors=True)
                    os.rename(staging / self.EXTRACTED_FOLDER_NAME, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _download(self, archive: Path) -> None:
        archive.parent.mkdir(parents=True, exist_ok=True)
        partial = archive.with_name(f"{archive.name}.{os.getpid()}.part")
        for attempt in range(1, self.DOWNLOAD_ATTEMPTS + 1):
            try:
                with requests.get(self.MODEL_DOWNLOAD_URL, stream=True, timeout=60) as response:
                    response.raise_for_status()
                    with partial.open("wb") as file:
                        for chunk in response.iter_content(chunk_size=1 << 20):
                            file.write(chunk)
                if _sha256(partial) == self._MODEL_SHA256:
                    os.replace(partial, archive)
                    return
                failure = EmbeddingModelError(f"{self.MODEL_DOWNLOAD_URL} does not match the expected SHA-256")
            except requests.RequestException as exc:
                failure = exc
            partial.unlink(missing_ok=True)
            if self._has_archive(archive):
                LOGGER.info("Another process downloaded %s", self.MODEL_NAME)
                return
            LOGGER.warning("Model download attempt %d/%d failed: %s", attempt, self.DOWNLOAD_ATTEMPTS, failure)
            if attempt < self.DOWNLOAD_ATTEMPTS:
                time.sleep(2 ** (attempt - 1))
        raise EmbeddingModelError(f"Could not download {self.MODEL_DOWNLOAD_URL}") from failure

    def _embed_batch(self, texts: list[str]) -> list[np.ndarray]:
        encodings = [self._tokenizer.encode(text) for text in texts]
        input_ids = np.array([encoding.ids for encoding in encodings], dtype=np.int64)
        attention_mask = np.array([encoding.attention_mask for encoding in encodings], dtype=np.int64)
        hidden_state = self._session.run(
            None,
            {"input_ids": input_ids, "attention_mask": attention_mask, "token_type_ids": np.zeros_like(input_ids)},
        )[0]
        weights = attention_mask[..., np.newaxis]
        pooled = (hidden_state * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
        norms = np.linalg.norm(pooled, axis=1)
        norms[norms == 0] = 1e-12
        return list((pooled / norms[:, np.newaxis]).astype(np.float32))


@dataclass(frozen=True, slots=True)
class EmbeddedEvent:
    fingerprint: str
    vector: np.ndarray
    always_original: bool = False


def is_duplicate(event: EmbeddedEvent, original: EmbeddedEvent) -> bool:
    """The duplicate rule of the event processor and the eval: one fingerprint and a near vector."""
    return (
        not event.always_original
        and event.fingerprint == original.fingerprint
        and cosine(event.vector, original.vector) < DUPLICATE_DISTANCE_THRESHOLD
    )


class EventEmbedder:
    """The single place that turns an event message into a fingerprint and an embedding.
    Shared by the event processor, the eval's dedup and the migration, so all of them produce
    identical results from identical messages."""

    def __init__(self):
        self.model = BgeSmallEnEmbeddingModel()

    def load(self) -> None:
        self.model.load()

    def embed(self, message: str) -> EmbeddedEvent:
        normalized = normalize(message)
        if not normalized.text:
            raise ValueError("Normalized message is empty")
        [vector] = self.model([normalized.text])
        return EmbeddedEvent(normalized.fingerprint, vector, normalized.always_original)

    def embed_many(self, messages: list[str]) -> list[EmbeddedEvent]:
        normalized = [normalize(message) for message in messages]
        vectors = self.model([event.text for event in normalized])
        return [
            EmbeddedEvent(event.fingerprint, vector, event.always_original)
            for event, vector in zip(normalized, vectors, strict=True)
        ]
