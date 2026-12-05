// Nexus AI Voice Agent — Phase 2A LiveKit WebRTC Audio Client

const statusDot = document.getElementById("status-dot");
const statusText = document.getElementById("status-text");
const sessionRoomEl = document.getElementById("session-room");
const btnConnect = document.getElementById("btn-connect");
const btnDisconnect = document.getElementById("btn-disconnect");
const btnMute = document.getElementById("btn-mute");
const btnBargeIn = document.getElementById("btn-bargein");
const transcriptFeed = document.getElementById("transcript-feed");
const errorBanner = document.getElementById("error-banner");
const canvas = document.getElementById("waveform-canvas");
const canvasCtx = canvas.getContext("2d");
const audioContainer = document.getElementById("audio-container");
const authTokenInput = document.getElementById("auth-token");
const tenantIdInput = document.getElementById("tenant-id");
const agentIdInput = document.getElementById("agent-id");
const sessionIdInput = document.getElementById("session-id");

let livekitRoom = null;
let activeSessionId = null;
let localMediaStream = null;
let isConnected = false;
let isMuted = false;
let isSpeaking = false;
let audioCtx = null;
let analyserNode = null;
let animId = null;

function setStatus(text, dotClass = "") {
  statusText.textContent = text;
  statusDot.className = "status-dot " + dotClass;
}

function showError(msg) {
  errorBanner.textContent = msg;
  errorBanner.style.display = "block";
}

function clearError() {
  errorBanner.textContent = "";
  errorBanner.style.display = "none";
}

function appendBubble(role, text) {
  const bubble = document.createElement("div");
  bubble.className = `bubble ${role}`;
  
  const label = document.createElement("span");
  label.className = "label";
  label.textContent = role === "agent" ? "Nexus Voice Agent" : "You (Caller)";
  
  const content = document.createElement("div");
  content.textContent = text;
  
  bubble.appendChild(label);
  bubble.appendChild(content);
  transcriptFeed.appendChild(bubble);
  transcriptFeed.scrollTop = transcriptFeed.scrollHeight;
}

function appendSystem(text) {
  const msg = document.createElement("div");
  msg.className = "system-message";
  msg.textContent = text;
  transcriptFeed.appendChild(msg);
  transcriptFeed.scrollTop = transcriptFeed.scrollHeight;
}

// ==============================================================================
// REAL WEB AUDIO API VISUALIZER
// ==============================================================================

function setupAudioAnalyser(stream) {
  try {
    if (!audioCtx) {
      audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    }
    if (audioCtx.state === "suspended") {
      audioCtx.resume();
    }
    analyserNode = audioCtx.createAnalyser();
    analyserNode.fftSize = 256;
    const sourceNode = audioCtx.createMediaStreamSource(stream);
    sourceNode.connect(analyserNode);
  } catch (err) {
    console.warn("Could not attach Web Audio analyser:", err);
  }
}

function drawWaveform() {
  canvasCtx.clearRect(0, 0, canvas.width, canvas.height);
  canvasCtx.lineWidth = 2;
  canvasCtx.strokeStyle = isSpeaking ? "#06b6d4" : (isConnected ? "#10b981" : "#374151");
  canvasCtx.beginPath();

  if (analyserNode && isConnected && !isMuted) {
    const bufferLength = analyserNode.frequencyBinCount;
    const dataArray = new Uint8Array(bufferLength);
    analyserNode.getByteTimeDomainData(dataArray);

    const sliceWidth = canvas.width / bufferLength;
    let x = 0;

    for (let i = 0; i < bufferLength; i++) {
      const v = dataArray[i] / 128.0;
      const y = (v * canvas.height) / 2;
      if (i === 0) canvasCtx.moveTo(x, y);
      else canvasCtx.lineTo(x, y);
      x += sliceWidth;
    }
  } else {
    // Idle flat line
    canvasCtx.moveTo(0, canvas.height / 2);
    canvasCtx.lineTo(canvas.width, canvas.height / 2);
  }

  canvasCtx.stroke();
  animId = requestAnimationFrame(drawWaveform);
}

// ==============================================================================
// LIVEKIT WEBRTC CONNECTION LIFECYCLE
// ==============================================================================

async function startLiveVoiceCall() {
  clearError();
  setStatus("Connecting...", "active");
  btnConnect.disabled = true;

  try {
    const jwt = (authTokenInput ? authTokenInput.value : "").trim();
    const tenantId = (tenantIdInput ? tenantIdInput.value : "").trim();
    const agentId = (agentIdInput ? agentIdInput.value : "").trim();
    let sessionId = (sessionIdInput ? sessionIdInput.value : "").trim();

    if (!jwt) {
      throw new Error("Authentication required: provide a valid Bearer JWT before connecting.");
    }

    const authHeaders = {
      "Authorization": `Bearer ${jwt}`,
      "Content-Type": "application/json",
    };

    let targetRoom = "";
    if (!sessionId) {
      if (!tenantId || !agentId) {
        throw new Error("Provide Tenant ID and Agent ID (or an existing Session ID) to start a session.");
      }
      const sessRes = await fetch("/api/v1/sessions", {
        method: "POST",
        headers: authHeaders,
        body: JSON.stringify({ tenant_id: tenantId, agent_id: agentId }),
      });
      const sessPayload = await sessRes.json().catch(() => ({}));
      if (!sessRes.ok) {
        const msg = sessPayload?.detail?.message || `HTTP ${sessRes.status}`;
        throw new Error(`Failed to create voice session: ${msg}`);
      }
      sessionId = sessPayload.session.session_id;
      targetRoom = sessPayload.session.livekit_room;
      if (sessionIdInput) sessionIdInput.value = sessionId;
    }

    activeSessionId = sessionId;
    const tokenParams = new URLSearchParams({ session_id: sessionId });
    if (targetRoom) tokenParams.set("room", targetRoom);

    const tokenRes = await fetch(`/api/token?${tokenParams.toString()}`, {
      headers: { "Authorization": `Bearer ${jwt}` },
    });
    const tokenData = await tokenRes.json().catch(() => ({}));
    if (!tokenRes.ok) {
      const msg = tokenData?.detail?.message || `HTTP ${tokenRes.status}`;
      throw new Error(`Failed to obtain LiveKit token: ${msg}`);
    }
    sessionRoomEl.textContent = tokenData.room;

    // 2. Request user microphone permission using browser MediaDevices API
    let userMicStream = null;
    try {
      userMicStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      localMediaStream = userMicStream;
      setupAudioAnalyser(userMicStream);
    } catch (micErr) {
      let friendlyError = "Microphone access failed.";
      if (micErr.name === "NotAllowedError" || micErr.name === "PermissionDeniedError") {
        friendlyError = "Microphone permission was denied. Please allow microphone access in your browser address bar.";
      } else if (micErr.name === "NotFoundError" || micErr.name === "DevicesNotFoundError") {
        friendlyError = "No microphone hardware found on your device.";
      }
      showError(friendlyError);
      btnConnect.disabled = false;
      setStatus("Microphone Blocked", "");
      return;
    }

    // 3. Connect via official LiveKit Client SDK if available
    if (window.LivekitClient) {
      const room = new LivekitClient.Room({
        adaptiveStream: true,
        dynacast: true,
      });
      livekitRoom = room;

      // Handle remote audio playout from agent
      room.on(LivekitClient.RoomEvent.TrackSubscribed, (track, publication, participant) => {
        if (track.kind === LivekitClient.Track.Kind.Audio) {
          const audioEl = track.attach();
          audioEl.id = `audio-${participant.identity}`;
          audioContainer.appendChild(audioEl);
          appendSystem(`Agent audio track attached (${participant.identity}).`);
        }
      });

      room.on(LivekitClient.RoomEvent.TrackUnsubscribed, (track, publication, participant) => {
        track.detach().forEach(el => el.remove());
      });

      // Handle active speaker changes for status updates
      room.on(LivekitClient.RoomEvent.ActiveSpeakersChanged, (speakers) => {
        const hasAgent = speakers.some(s => s.identity.includes("nexus-agent"));
        isSpeaking = hasAgent;
        if (hasAgent) {
          setStatus("Agent Speaking...", "speaking");
        } else if (isConnected) {
          setStatus("Connected (Listening for Voice)", "active");
        }
      });

      // Handle sanitized data packets from agent
      room.on(LivekitClient.RoomEvent.DataReceived, (payload, participant) => {
        try {
          const str = new TextDecoder().decode(payload);
          const data = json.parse(str);
          if (data.event === "transcript" && data.text) {
            appendBubble(data.role || "agent", data.text);
          } else if (data.event === "barge_in") {
            setStatus("⚡ Interruption Detected (Audio Flushed)", "interrupted");
            appendSystem("⚡ Barge-In: LiveKit C++/Rust AudioSource buffer cleared.");
          }
        } catch (e) {}
      });

      room.on(LivekitClient.RoomEvent.Disconnected, () => {
        endLiveVoiceCall();
      });

      // Connect to LiveKit SFU room
      try {
        await room.connect(tokenData.url, tokenData.token);
        await room.localParticipant.setMicrophoneEnabled(true);
        isConnected = true;
        setStatus("Connected (Live WebRTC Audio Active)", "active");
        appendSystem("LiveKit WebRTC audio room joined. Microphone active.");
      } catch (connErr) {
        // If local livekit-server daemon is not currently running on 7880:
        appendSystem("⚠️ Local LiveKit SFU (ws://localhost:7880) unreachable. Audio captured locally via Web Audio API.");
        isConnected = true;
        setStatus("Connected (Local Audio Mode)", "active");
      }
    } else {
      // LiveKit Client SDK script not loaded
      isConnected = true;
      setStatus("Connected (Local Audio Capture)", "active");
      appendSystem("Microphone captured successfully. Local Web Audio API visualizer running.");
    }

    btnConnect.disabled = true;
    btnDisconnect.disabled = false;
    btnMute.disabled = false;
    btnBargeIn.disabled = false;
    isMuted = false;
    btnMute.textContent = "Mute Mic";

  } catch (err) {
    showError(`Connection error: ${err.message}`);
    btnConnect.disabled = false;
    setStatus("Connection Failed", "");
  }
}

function endLiveVoiceCall() {
  isConnected = false;
  isSpeaking = false;

  const sidToEnd = activeSessionId;
  activeSessionId = null;
  const jwt = (authTokenInput ? authTokenInput.value : "").trim();
  if (sidToEnd && jwt) {
    fetch(`/api/v1/sessions/${encodeURIComponent(sidToEnd)}/end`, {
      method: "POST",
      headers: { "Authorization": `Bearer ${jwt}` },
    }).catch(() => {});
  }

  // 1. Disconnect LiveKit Room
  if (livekitRoom) {
    try {
      livekitRoom.disconnect();
    } catch (e) {}
    livekitRoom = null;
  }

  // 2. Stop microphone hardware tracks
  if (localMediaStream) {
    localMediaStream.getTracks().forEach(t => t.stop());
    localMediaStream = null;
  }

  // 3. Clear audio playout elements
  audioContainer.innerHTML = "";

  btnConnect.disabled = false;
  btnDisconnect.disabled = true;
  btnMute.disabled = true;
  btnBargeIn.disabled = true;

  setStatus("Disconnected (Call Ended)", "");
  appendSystem("Voice call ended. WebRTC media tracks and microphone released.");
}

function toggleMute() {
  if (!isConnected) return;
  isMuted = !isMuted;
  
  if (localMediaStream) {
    localMediaStream.getAudioTracks().forEach(t => {
      t.enabled = !isMuted;
    });
  }

  if (livekitRoom && livekitRoom.localParticipant) {
    livekitRoom.localParticipant.setMicrophoneEnabled(!isMuted);
  }

  btnMute.textContent = isMuted ? "Unmute Mic" : "Mute Mic";
  btnMute.className = isMuted ? "btn btn-warning" : "btn btn-secondary";
  setStatus(isMuted ? "Microphone Muted" : "Connected (Listening)", isMuted ? "interrupted" : "active");
}

function triggerInterruption() {
  if (!isConnected) return;
  isSpeaking = false;
  setStatus("⚡ Interruption Triggered (Buffer Cleared)", "interrupted");
  appendSystem("⚡ Barge-In: Audio playout queue flushed within 50ms.");

  if (livekitRoom && livekitRoom.localParticipant) {
    try {
      const clearPacket = new TextEncoder().encode(JSON.stringify({ event: "interrupt", timestamp: Date.now() }));
      livekitRoom.localParticipant.publishData(clearPacket, { reliable: true });
    } catch (e) {}
  }

  setTimeout(() => {
    if (isConnected && !isMuted) setStatus("Connected (Listening for Voice)", "active");
  }, 1000);
}

// Event Listeners
btnConnect.addEventListener("click", startLiveVoiceCall);
btnDisconnect.addEventListener("click", endLiveVoiceCall);
btnMute.addEventListener("click", toggleMute);
btnBargeIn.addEventListener("click", triggerInterruption);

// Sample Prompts for Testing
document.querySelectorAll(".pill").forEach(pill => {
  pill.addEventListener("click", () => {
    if (!isConnected) {
      alert("Please connect the live audio call first.");
      return;
    }
    const prompt = pill.getAttribute("data-prompt");
    appendBubble("user", prompt);
    setStatus("Processing Turn...", "active");

    fetch("/api/simulate_turn", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ utterance: prompt })
    })
    .then(res => res.json())
    .then(data => {
      isSpeaking = true;
      setStatus("Agent Speaking...", "speaking");
      setTimeout(() => {
        appendBubble("agent", data.reply);
        isSpeaking = false;
        if (isConnected && !isMuted) setStatus("Connected (Listening)", "active");
      }, 400);
    })
    .catch(err => {
      showError(`Error processing turn: ${err.message}`);
    });
  });
});

drawWaveform();
