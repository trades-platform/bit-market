// Streaming client for the agentic AI analysis endpoint.
//
// EventSource cannot send a POST body or an Authorization header, so we stream
// the `text/event-stream` response manually via fetch + a ReadableStream
// reader and parse SSE frames ourselves.

export interface AiAnalysisRequest {
  instrument_ids: number[]
  messages: { role: "user" | "assistant"; content: string }[]
  provider_id?: number | null
  conversation_id?: number | null
}

export interface AiEvent {
  event: string
  data: Record<string, unknown>
}

function parseFrame(frame: string): AiEvent | null {
  let event = "message"
  const dataLines: string[] = []
  for (const line of frame.split("\n")) {
    if (line.startsWith("event:")) {
      event = line.slice(6).trim()
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trim())
    }
  }
  if (dataLines.length === 0) return null
  try {
    return { event, data: JSON.parse(dataLines.join("\n")) }
  } catch {
    return null
  }
}

export async function streamAiAnalysis(
  payload: AiAnalysisRequest,
  onEvent: (event: AiEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const token = localStorage.getItem("access_token")
  const response = await fetch("/api/v1/analysis/ai", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(payload),
    signal,
  })

  if (!response.ok) {
    let detail = `HTTP ${response.status}`
    try {
      const body = await response.json()
      if (typeof body.detail === "string") detail = body.detail
    } catch {
      // keep the status-based message
    }
    throw new Error(detail)
  }

  const reader = response.body?.getReader()
  if (!reader) throw new Error("响应不支持流式读取")

  const decoder = new TextDecoder()
  let buffer = ""
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let boundary = buffer.indexOf("\n\n")
    while (boundary !== -1) {
      const frame = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      const parsed = parseFrame(frame)
      if (parsed) onEvent(parsed)
      boundary = buffer.indexOf("\n\n")
    }
  }
}
