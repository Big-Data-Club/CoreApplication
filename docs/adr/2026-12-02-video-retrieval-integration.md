# Timestamped video evidence and DeepSearch integration

Status: citation/playback foundation implemented locally; multimodal worker integration proposed.
Owner: AI service / LMS frontend. Reviewed 2026-12-02.

## Repository evidence

The review inspected source, not only the README, at these revisions of
[video-deepsearch](https://github.com/Big-Data-Club/video-deepsearch):

- `main`: `435eb96936094a6715405a17a7ee6ccdada3a91b`.
- `improve`: `6b49ac7ac4f8ae007d0776162711c7fcea468483`.
- `bench`: discovered at `a85e610d44d2406ceb0dca4e1779871b4573f247`;
  the benchmark implementation inspected here is the copy on `improve`.

Main's README describes v1 components that are absent from its source tree.
Improve contains `src/video_search/v1/int8_engine.py`, route-aware clip cutters,
model revisions and benchmark artifacts. Its inspected `app.py` still imports
`pipeline.py`, whose `combined_search` calls `jobs/visual_pipeline.py` and the
older visual/text stack. The new engine's presence is not evidence that this
Streamlit entry point runs it. An explicit adapter and smoke test are required.

| Concern | BDC Hub today | DeepSearch source worth reusing |
| --- | --- | --- |
| Ownership | LMS content/course scope, existing worker and job status | Standalone local jobs; requires an LMS authorization adapter |
| Speech | Captions first for YouTube; uploaded audio uses CPU int8 faster-whisper; timestamped chunks | Transcript search, lexical/dense retrieval and clip context refinement |
| Visuals | At most eight sparse sampled frames by default; optional Gateway descriptions | FFmpeg PTS validation, SSIM deduplication, periodic frame coverage, visual/text/OCR ranking |
| Search | Existing GraphRAG, Qdrant text space and parent passages | Rank fusion, distinct screen anchors and speech support spans, bounded temporal grouping |
| Artifacts | Current auto-index persistence, without generation-swapped publication | Source/config/model signatures, dimension/count checks, complete manifests, staged local directory replacement |
| Runtime | Constrained CPU K3s worker | Heavy Torch/Transformers/Triton INT8 stack on improve; not a drop-in CPU dependency |

Useful upstream files are `embeddings/visual_search.py`,
`jobs/visual_pipeline.py`, `jobs/saved_job.py`, `retrieval/vector_store.py`,
`segmentation/scene_fusion.py`, and the experimental `v1/` modules. Reuse selected
algorithms behind a service contract; importing `pipeline.py` also imports
Streamlit/provider-specific runtime and is inappropriate for the LMS worker.

Upstream benchmark results are author-reported, not reproduced on BDC lecture
videos. Checkpoint sizes and a reported VRAM figure do not establish production
capacity: decoding, activations, frame batches and concurrent requests need
additional headroom. No remote project code or models were executed for review.

## Implemented foundation

- Existing `start_time_sec` / `end_time_sec` fields now survive mentor search,
  explanation, ReAct references and retrieval-specialist references. Timestamped
  sources without a chunk ID no longer collapse solely because their text matches.
- The reference preview displays a time range. It resolves the authenticated LMS
  content/section/course hierarchy before creating a lesson URL. Only canonical
  video content receives `sourceStart` / `sourceEnd`. No model-provided media URL
  or new public file endpoint is introduced.
- YouTube/Vimeo embeds open at the requested second. Uploaded-file playback seeks
  after metadata loads, also when only `file_path` exists. Seek parameters apply
  only to the selected content ID. Playback does not automatically start or stop
  at the citation end; the range describes evidence, not a restricted clip.
- Transcript boundaries reject non-finite times and round the latest segment end
  upward, including overlapping speech. Current jumps locate a retrieved passage,
  not an individual word.
- Sparse frame descriptions support a sampled instant, not the entire interval
  until the next sample. They are marked `figure`, `model_generated` and
  `sampled_frame`; placeholder descriptions are excluded. Existing graph guards
  keep figure-only evidence out of automatic concept creation. Text retrieval
  remains possible. Sampling includes the beginning and remains bounded.

No schema migration, new Kafka topic, new model download or bootstrap binding is
needed for these changes. Ship the AI image and frontend together. Existing
timestamped transcript chunks can benefit without a rebuild; the corrected frame
provenance requires fresh extraction. Do not bulk force-reindex production data:
the existing force flow removes old content before replacing it (see the
[document preprocessing decision](2026-12-02-structured-document-preprocessing.md)).

## Proposed integration

```mermaid
flowchart TD
    LMS[LMS authorized content and indexing job] --> W[Existing indexing worker]
    W --> A[Caption or ASR with source timestamps]
    W --> V[Bounded scene/keyframe extraction]
    V --> O[OCR and visible-image description via Gateway]
    A --> T[Text chunks and text vectors]
    O --> T
    V -. optional GPU phase .-> M[Separate multimodal vectors]
    T --> R[Authorized candidate retrieval]
    M --> R
    R --> F[Rank fusion and temporal deduplication]
    F --> C[Bounded clip refinement and evidence selection]
    C --> E[Agent answer with content ID and timestamps]
    E --> P[Authenticated LMS preview and player]
```

### Evidence before summaries

Persist distinct evidence types: `speech`, `ocr`, `sampled_frame` and eventually
`video_window`. Each needs content ownership, source hash, pipeline/model revision,
original timestamp/PTS, language and extraction status. Keep speech spans separate
from exact screen anchors. Store summaries as derived navigation aids; answers
cite original evidence. Preserve OCR text separately from generated interpretation.
Do not turn a generated caption or summary into global graph facts automatically.

Introduce word-level timestamps only where exact phrase seeking is needed.
Use scene changes plus a maximum time gap and duplicate-frame detection for slides;
scene detectors alone miss static slides and may overreact to motion. Include
sampled coverage and omitted regions in job quality diagnostics. Eight images
cannot establish complete visual coverage of a two-hour lecture. Current silent
videos still fail the audio-first extraction path; visual-only support is future
work and must not be reported as full audio/video indexing.

### Search without model-space mixing

Keep BGE text retrieval for speech/OCR/descriptions so videos and PDFs share the
existing agent tool. Add lexical search for code, formula labels and exact terms.
If adopting DeepSearch's image embedding engine, create a separate collection or
named vector with its own model revision and dimension. Never insert those vectors
into the BGE space or sum unrelated raw cosine scores. Retrieve candidates per
modality, fuse ranks (for example RRF), then merge duplicates by temporal overlap
and evidence identity. Diverse evidence types may support one answer without
inflating the number of citations with repeated overlapping chunks.

Use query-dependent speech/screen routing as a hint, not an exclusion rule. Refine
only a bounded set of top candidate windows; a visual verifier may inspect actual
frames there through Gateway `vlm_describe`. Reuse `document_ocr` for selected
slide images where supported, with explicit page/image semantics. These are
proposed calls, not newly configured tasks. Keep local ASR independent. Do not
send a complete lecture to an LLM on every question or treat image descriptions
as a temporal action-understanding model.

### Worker and publication contract before GPU rollout

Keep CPU extraction/indexing off HTTP requests. Reuse the existing documented
document event and status path initially; no renamed topic is required for this
foundation. If adding an isolated GPU stage, first define a versioned contract in
`docs/DATA_PLATFORM.md` with producer/consumer, stable event/job key, content scope,
source revision, correlation ID, artifact reference, timeout and failure semantics.
Do not put raw videos, signed URLs or credentials in Kafka messages.

Use an idempotency key derived from content ID, source hash and pipeline revision.
Checkpoint decode/ASR/OCR/embedding separately. Bound simultaneous FFmpeg, ASR,
provider and GPU calls independently; CPU thread counts and video decoding can
exhaust the node before model memory does. Avoid sharing an unlimited ASR instance
across jobs. Retriable failures back off; exhausted jobs retain a visible failure
without killing the consumer or blocking unrelated partitions.

Build a new index generation, validate coverage/artifact counts/vector dimensions,
then switch an active generation pointer. Retries must not duplicate evidence;
failure must retain the previous searchable generation. Upstream's local atomic
directory replacement is useful but does not make PG/Qdrant/object storage atomic.
Cross-store publication requires explicit generation filtering and recovery.

All retrieval paths enforce course/content permissions before candidate text or
thumbnails reach the model. A worker accepts opaque authorized source IDs, not an
arbitrary fetch URL. Keep private artifacts in protected storage with bounded
signed access when required; do not expose upstream's local paths/cache folders.
Extracted media text is untrusted evidence, never tool or system instructions.

For upstream reuse, retain the original repository/history and attribution; pin
the reviewed commit for an adapter/package rather than copying the complete
Streamlit application into `ai-service`. Separate GPU deployment is conditional
on measured capacity. Do not add the INT8 stack to every AI HTTP/memory worker.

## Rollout and acceptance

1. Pilot the implemented citation path on existing timestamped uploads and
   captioned YouTube lessons; verify access denial and player location.
2. On staging content, evaluate scene-aware frames, OCR and transcript quality
   against original video. Add checkpoints and generation publication before
   rebuilding existing production indexes.
3. Benchmark a pinned DeepSearch adapter on available hardware. Enable optional
   multimodal vectors only after quality and resource gates pass; retain the
   transcript retrieval path as a documented lower-coverage mode.

Use separate speech, slide/code, diagram and temporal-action query sets, including
Vietnamese speech and English technical terms. Split holdouts by video/course.
Measure evidence Recall@k, temporal IoU, jump error in seconds, citation accuracy,
ASR/OCR errors, visual coverage, forbidden-source leakage, index time, p50/p95
search latency, RAM/VRAM and provider cost. Exact jump and full relevant-window
overlap are different metrics. Include duplicate events, interrupted jobs,
replaced sources, revoked access, silent videos and provider timeouts. Unit tests
validate contracts; they do not establish model retrieval quality.

## Research basis

- [TwelveLabs search](https://docs.twelvelabs.io/v1.3/docs/guides/search): index
  asynchronously; search moments using visual/audio/transcription signals.
- [Gemini video understanding](https://ai.google.dev/gemini-api/docs/video-understanding):
  timestamp-aware video inputs, clipping and frame sampling. Use bounded candidate
  inspection rather than assuming sparse sampling captures every detail.
- [Video-RAG](https://arxiv.org/abs/2411.13093): visually aligned speech/OCR and
  other auxiliary evidence complement video frames; useful design evidence, not
  a guarantee for this deployment.
- [VideoRAG](https://arxiv.org/abs/2501.05874): multi-video retrieval and visual
  context are relevant to corpus-level questions.
- [PySceneDetect detectors](https://www.scenedetect.com/docs/latest/api/detectors.html):
  content/adaptive detection options for the proposed scene stage.
- [Video embedding segments](https://docs.cloud.google.com/bigquery/docs/generate-video-embedding):
  explicit temporal windows for a dedicated multimodal index.
