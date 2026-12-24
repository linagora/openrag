---
title: ✨ Key Features
---

### 📁 Rich File Format Support
[OpenRag](https://open-rag.ai/) supports a comprehensive range of file formats for seamless document ingestion:

* **Text Files**: `txt`, `md`
* **Tabular Data**: `csv`, `xlsx`, `xlsm` - Row-preserving batch ingestion with independent table extraction (each worksheet read in one pass, however its tables are laid out), worksheet context, and formula metadata. Charts, including Office 2016 types such as waterfall and treemap, are indexed with their data, text labels and the text drawn on them; worksheet text boxes are indexed too. Hidden columns are skipped; hidden rows are skipped too, except in the range of an active filter, where they are indexed. Macros are never executed. See the [XLSX ingestion guide](/openrag/documentation/xlsx_ingestion/)
* **Document Files**: `pdf`, `docx`, `doc`, `pptx`, `odt`, `odp` - Advanced PDF parsing with OCR support and Office document processing
* **E-mail**: `eml` - Message body and headers, with attachments parsed through their own format's pipeline
* **Audio Files**: `wav`, `mp3`, `flac`, `ogg`, `aac`, `wma` - Audio transcription and content extraction
* **Video Files**: `mp4`, `flv` - Speech transcription from the audio track
* **Images**: `png`, `jpeg`, `jpg`, `svg` - Vision Language Model (VLM)-powered image captioning and analysis

All files are converted to **Markdown format** for consistent processing across document types. When image captioning is enabled, any image the parser can extract is replaced with an AI-generated description.

### 🎵 Audio & Video File Processing
Audio and video files are transcribed via local Whisper or OpenAI-compatible transcription endpoints, with flexible deployment options:

* **Supported formats**: `wav`, `mp3`, `flac`, `ogg`, `aac`, `flv`, `wma`, `mp4`
* **Speech-to-text endpoint** (default) - Deploy Whisper as an OpenAI-compatible service using vLLM; the bundled one needs a GPU
* **OpenAI drop-in** - Use any OpenAI transcription API as an alternative
* **Local Whisper** - Whisper runs inside OpenRAG, on Ray, with `INDEXING_BACKEND=ray` only

For configuration details, refer to the [Audio Loader documentation](/openrag/documentation/env_vars/#audio-loader).


### 🎛️ Native Web-Based Admin UI
Experience intuitive document management through our built-in web interface.

<details>

<summary>Admin UI Features</summary>

* **Drag-and-drop file upload** with batch processing capabilities
* **Real-time indexing progress** monitoring and status updates
* **Admin Dashboard** to monitor RAG components (Indexer, VectorDB, TaskStateManager, etc)
* **Partition management** - organize documents into logical collections
* **Visual document preview** and metadata inspection
* **Search and filtering** capabilities for indexed content

</details>

### 🗂️ Partition-Based Architecture
Organize your knowledge base with flexible partition management:
* **Multi-tenant support** - isolate different document collections

### 💬 Interactive Chat UI with Source Attribution
Engage with your documents through our sophisticated chat interface:

<details>

<summary>Chat UI Features</summary>

* **Chainlit-powered UI** - modern, responsive chat experience
* **Source transparency** - every response includes relevant document references
</details>


### 🔌 OpenAI API Compatibility
[OpenRag](https://open-rag.ai/) API is tailored to be compatible with the OpenAI format (see the [openai-compatibility section](/openrag/documentation/api/#-openai-compatible-chat) for more details), enabling seamless integration of your deployed RAG into popular frontends and workflows such as OpenWebUI, LangChain, N8N, and more. This ensures flexibility and ease of adoption without requiring custom adapters.

<details>

<summary>Summary of features</summary>

* **Drop-in replacement** for OpenAI API endpoints
* **Compatible with popular frontends** like OpenWebUI, LangChain, N8N, and more
* **Authentication support** - secure your API with token-based auth

</details>


### ⚡ Distributed Ray Deployment
Scale your RAG pipeline across multiple machines and GPUs.
<details>

<summary>Distributed Ray Deployment</summary>

* **Horizontal scaling** - distribute processing across worker nodes
* **GPU acceleration** - optimize inference across available hardware
* **Resource management** - intelligent allocation of compute resources
* **Monitoring dashboard** - real-time cluster health and performance metrics

See the section on [distributed deployment in a ray cluster](#5-distributed-deployment-in-a-ray-cluster) for more details

</details>

### 🌐 Web Search Augmentation
Enhance RAG responses with live web search results. When enabled, the LLM can combine document context with up-to-date information from the web.

<details>

<summary>Web Search Features</summary>

* **Combined mode** — RAG retrieval and web search run concurrently; web results are appended as additional sources alongside document sources
* **Web-only mode** — Skip RAG entirely by omitting the partition; uses web results as the sole context
* **Content fetching** — The top 3 URLs are fetched in parallel (1s timeout) and their main content is extracted, providing richer context than search snippets alone
* **Boilerplate filtering** — Navigation, footers, headers, and other non-content HTML elements are stripped before extraction
* **Graceful fallback** — If web search fails or returns no results, the pipeline continues with document context only (or falls back to direct LLM mode)
* **Source attribution** — Web sources are tagged with `source_type: "web"` in the response, distinct from `source_type: "document"`

</details>

### 🔍 Advanced Retrieval & Reranking
[OpenRag](https://open-rag.ai/) Leverages state-of-the-art retrieval techniques for superior accuracy.

<details>

<summary>Implemented advanced retrieval techniques</summary>

* **Hybrid search** - combines semantic similarity with **`BM25` keyword** matching
* **Contextual retrieval** - Anthropic's technique for enhanced chunk relevance
* **Multilingual reranking** - using `Alibaba-NLP/gte-multilingual-reranker-base`

</details>
