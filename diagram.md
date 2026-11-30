# AegisBand System Diagram

Below is the architectural workflow and pipeline flow for the AegisBand system, depicting the end-to-end data replay, message brokering, ML inference, and tiered cloud escalation loop.

```mermaid
flowchart TD
    %% Colors & Style definitions
    classDef default fill:#f9f9fb,stroke:#333,stroke-width:1px,color:#333;
    classDef highlight fill:#e1f5fe,stroke:#0288d1,stroke-width:2px,color:#01579b;
    classDef edgeClass fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px,color:#1b5e20;
    classDef brokerClass fill:#fff3e0,stroke:#ef6c00,stroke-width:2px,color:#e65100;
    classDef cloudClass fill:#efebe9,stroke:#4e342e,stroke-width:2px,color:#3e2723;
    classDef alertClass fill:#ffebee,stroke:#c62828,stroke-width:2px,color:#b71c1c;

    subgraph Data_Source ["1. DATA SOURCE & REPLAY"]
        WEDA["WEDA-FALL Dataset<br>(50Hz Accelerometer, e.g. F01/U13_R01_accel.csv or D10)"]
        Replay["Data Replay<br>(replay.py)<br>Streams at configurable speeds"]
        WEDA --> Replay
    end
    class Data_Source highlight;

    subgraph Broker ["2. MQTT BROKER"]
        MQTT["Mosquitto MQTT Broker<br>(Publish / Subscribe)"]
    end
    class Broker brokerClass;

    subgraph Edge ["3. EDGE LAYER (edge.py)"]
        Wearable["Wearable Band / Device<br>(Fall Detection Inference)"]
        Windows["Processing Windows"]
        Model["Frozen WEDA-FALL ML Model"]
        Latency["Latency Tracking (ms)"]
        
        Wearable --> Windows --> Model --> Latency
    end
    class Edge edgeClass;

    subgraph Cloud ["4. CLOUD & AGENT LAYER (cloud.py - Port 8002)"]
        Router{"Event Classifier &<br>Severity Router"}
        
        %% High Severity Path
        subgraph High ["High Severity Path"]
            Immediate["Immediate Nurse Alert<br>& Approval Prompt<br>(Bypasses LLM, Zero-Delay)"]
        end
        
        %% Medium Severity Path
        subgraph Medium ["Medium Severity Path"]
            Gemini["Context Eval via Gemini LLM<br>(ask_llm) with Fallback Rules"]
            PatientCheck{"[PATIENT]<br>'Are you OK?' Check-in"}
            EscalateNurse["[NURSE] Escalation Alert<br>(If no reply in 15s)"]
            PatientFine["Patient Replies 'Fine'<br>(Task Resolved)"]
            
            Gemini --> PatientCheck
            PatientCheck -- "No reply < 15s" --> EscalateNurse
            PatientCheck -- "Replies Fine" --> PatientFine
        end
        
        %% Low Severity Path
        subgraph Low ["Low / Quiet Path"]
            Quiet["Quiet Handled<br>(No Escalation)"]
        end
        
        DecisionLog[("Decision Logging<br>(logs/decisions.jsonl)<br>Saves decisions, status, and latency")]
        
        Router -->|High Severity| Immediate
        Router -->|Medium Severity| Gemini
        Router -->|Low / Quiet| Quiet
        Router --> DecisionLog
    end
    class Cloud cloudClass;

    subgraph Notification ["5. NOTIFICATION & APPROVAL LOOP (Telegram + API)"]
        Telegram["Telegram & Telegram API<br>(via .env TELEGRAM_CHAT_ID)"]
        ApproveAPI["/approve/{event_id} on Cloud Server<br>(Human confirm emergency escalation)"]
    end
    class Notification alertClass;

    %% Global Connections
    Replay -->|Publish| MQTT
    MQTT -->|Subscribe| Wearable
    Latency -->|Forward Events| Router
    Immediate --> Telegram
    EscalateNurse --> Telegram
    Telegram -.->|Approval / Responses| ApproveAPI
    ApproveAPI --> Router