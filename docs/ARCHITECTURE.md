# Media Publishing — Technical Architecture

Current state baseline: 2026-12-29. Shared pipeline for Taotao and BL. Update this document when architecture changes.

```mermaid
flowchart TB
  U["Client Layer: Browser / iPhone"]
  subgraph UI["Presentation & Control Layer"]
    T["taotao.ipynb"]
    B["bl.ipynb"]
    D["dashboard.ipynb"]
    BD["bl_dashboard.ipynb"]
  end
  G["GitHub Repository · main<br/>lilycao2026/lilycao2026.github.io"]
  U --> T & B & D & BD
  subgraph C["Google Colab Runtime · Python / Linux / CPU / GPU / Temporary Disk"]
    TC["taotao/colab.py"]
    BC["taotao/bl.py"]
    P["pipeline.py · Orchestration Engine<br/>Recovery / Retry / Prefetch"]
    S["Source Adapter · sources / Baidu"]
    V["Media Engine · video_joiner.py"]
    SUB["Subscription · subscribe.py"]
    M["Metadata · meta / research"]
    CV["Cover Generator · cover.py"]
    ST["State Manager · store / gdrive"]
    F["FFmpeg / FFprobe / Pillow"]
    Y["youtube.py · API Client"]
    TC & BC --> P
    P --> S & V & SUB & M & CV & ST & Y
    V & SUB & CV --> F
  end
  T --> TC
  B --> BC
  G -. "HTTPS tar.gz bootstrap" .-> TC & BC
  BA["Baidu Cloud · Source Files"]
  DR["Google Drive · Persistent Files / Job State"]
  API["YouTube Data API v3 · OAuth 2.0 / Resumable Upload"]
  S --> BA
  ST <--> DR
  Y --> API
  API --> TA["Taotao Channel"] & BL["BL Channel"]
  D & BD -. "Management interfaces" .-> DR
  classDef control fill:#eee5fa,stroke:#a18ac8,color:#443047
  classDef engine fill:#eaf2fd,stroke:#7697c4,color:#234774
  classDef storage fill:#e4f3e7,stroke:#83b295,color:#285d3d
  classDef external fill:#fbe5e5,stroke:#d69a9a,color:#9a2929
  class T,B,D,BD control
  class TC,BC,P,S,V,SUB,M,CV,ST,F,Y engine
  class DR storage
  class API,TA,BL external
```

## Technology stack

- Presentation: Colab notebooks.
- Source control: GitHub main.
- Compute: temporary Google Colab runtime, Python, CPU/GPU.
- Media processing: FFmpeg, FFprobe, Pillow; GPU encoding where available.
- Persistent storage: Google Drive, file-based job state.
- External services: Baidu Cloud, YouTube Data API v3.
- Architecture pattern: shared modular pipeline with per-channel configuration.

## Security and operational boundaries

The two upload notebooks were observed downloading the main branch archive via anonymous HTTPS. Before changing repository visibility to private, configure authenticated bootstrap and test all four notebooks. Do not commit credentials. Google Drive is not Google Cloud Storage; managed Colab runtime is not evidence of a user-managed GCP VM. The YouTube API project and OAuth configuration are separate from runtime infrastructure.

Dashboard internal call paths and exact credential storage have not been fully audited; dashed management links are conceptual. Subscription overlay changes were committed but runtime validation remains pending. Existing uploads are not retroactively changed.

## Entry points

- [Taotao upload](../taotao.ipynb)
- [Taotao dashboard](../dashboard.ipynb)
- [BL upload](../bl.ipynb)
- [BL dashboard](../bl_dashboard.ipynb)
- [Pipeline](../taotao/pipeline.py)
- [Video engine](../video_joiner.py)
- [Subscription](../taotao/subscribe.py)
