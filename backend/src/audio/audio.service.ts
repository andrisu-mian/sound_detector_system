import { Injectable, OnModuleInit, OnModuleDestroy, Logger } from '@nestjs/common';
import type { FfmpegCommand } from 'fluent-ffmpeg';
import { PassThrough } from 'stream';
import * as path from 'path';
import * as fs from 'fs';
import { WebSocket } from 'ws';

// ─── fluent-ffmpeg import ─────────────────────────────────────────────────────
// fluent-ffmpeg is a pure CommonJS package: its factory is module.exports itself.
//
// NestJS compiles with "module": "commonjs" (default tsconfig), so TypeScript
// emits `require()` calls for all imports. The problem is that TypeScript's
// `import * as X from 'cjs-pkg'` binds the *namespace* object, not the
// callable export — hence "ffmpeg is not a function".
//
// The fix: use a plain `require()` cast to pull the factory directly.
// eslint-disable-next-line @typescript-eslint/no-require-imports
const ffmpeg = require('fluent-ffmpeg') as any;
// ─────────────────────────────────────────────────────────────────────────────

const DEFAULT_OUTPUT_DIR = path.join(process.cwd(), 'outputs');
let OUTPUT_DIR = DEFAULT_OUTPUT_DIR;

@Injectable()
export class AudioService implements OnModuleInit, OnModuleDestroy {
  private readonly logger = new Logger(AudioService.name);

  private systemStream: PassThrough | null = null;
  private micStream: PassThrough | null = null;

  private systemCommand: FfmpegCommand | null = null;
  private micCommand: FfmpegCommand | null = null;

  private systemSessionActive = false;
  private micSessionActive = false;

  private systemFinished = false;
  private micFinished = false;

  // ─── Pipecat Monitor WebSocket (unidirectional forwarder) ─────────────────
  private pipecatWs: WebSocket | null = null;
  private pipecatReconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private pipecatConnected = false;

  onModuleInit() {
    // ─── Manual .env loader ──────────────────────────────────────────────────
    // Since dotenv is not installed, we parse the .env file ourselves if it exists.
    const envPath = path.join(process.cwd(), '.env');
    if (fs.existsSync(envPath)) {
      const content = fs.readFileSync(envPath, 'utf8');
      content.split(/\r?\n/).forEach((line) => {
        const [key, ...vals] = line.split('=');
        if (key && vals.length > 0) {
          const val = vals.join('=').trim();
          if (!process.env[key.trim()]) {
            process.env[key.trim()] = val;
          }
        }
      });
      this.logger.log('Loaded .env file manually');
    }

    // ─── FFmpeg Path ────────────────────────────────────────────────────────
    if (process.env.FFMPEG_PATH) {
      const resolvedPath = path.resolve(process.env.FFMPEG_PATH);
      if (fs.existsSync(resolvedPath)) {
        ffmpeg.setFfmpegPath(resolvedPath);
        this.logger.log(`Using custom FFmpeg path: ${resolvedPath}`);
      } else {
        this.logger.error(`FFMPEG_PATH defined but not found: ${resolvedPath}`);
      }
    }

    // ─── Output Directory ──────────────────────────────────────────────────
    OUTPUT_DIR = process.env.OUTPUT_DIR ? path.resolve(process.env.OUTPUT_DIR) : DEFAULT_OUTPUT_DIR;
    if (!fs.existsSync(OUTPUT_DIR)) {
      fs.mkdirSync(OUTPUT_DIR, { recursive: true });
    }
    this.logger.log(`Output directory: ${OUTPUT_DIR}`);

    // ─── Pipecat Monitor Connection ─────────────────────────────────────────
    const pipecatUrl = process.env.PIPECAT_MONITOR_URL;
    if (pipecatUrl) {
      this.connectToPipecat(pipecatUrl);
    } else {
      this.logger.warn('PIPECAT_MONITOR_URL not set — audio forwarding to voice-orchestrator disabled');
    }
  }

  onModuleDestroy() {
    this.finalizeSystemAudio();
    this.finalizeMicAudio();
    this.closePipecatConnection();
  }

  // ─── Session lifecycle ────────────────────────────────────────────────────

  /**
   * Called when a system client connects.
   * Creates a fresh PassThrough + ffmpeg pipeline.
   */
  startSystemSession() {
    if (this.systemSessionActive) return;
    this.systemSessionActive = true;
    this.systemStream = new PassThrough();
    this.systemCommand = this.buildFfmpegCommand(
      'system',
      this.systemStream,
      path.join(OUTPUT_DIR, 'system.mp3'),
    );
    this.systemFinished = false;
    this.logger.log('System audio session started');
  }

  startMicSession() {
    if (this.micSessionActive) return;
    this.micSessionActive = true;
    this.micStream = new PassThrough();
    this.micCommand = this.buildFfmpegCommand(
      'mic',
      this.micStream,
      path.join(OUTPUT_DIR, 'audio.mp3'),
    );
    this.micFinished = false;
    this.logger.log('Mic audio session started');
  }

  /**
   * Called when the last client of a type disconnects.
   * Ends the stream so ffmpeg can flush & close the MP3 properly.
   */
  finalizeSystemAudio() {
    if (!this.systemSessionActive) return;
    this.systemSessionActive = false;
    this.systemStream?.end();
    this.systemStream = null;
    this.systemCommand = null;
    this.logger.log('System audio session finalized → system.mp3');
  }

  finalizeMicAudio() {
    if (!this.micSessionActive) return;
    this.micSessionActive = false;
    this.micStream?.end();
    this.micStream = null;
    this.micCommand = null;
    this.logger.log('Mic audio session finalized → audio.mp3');
  }

  // ─── Data ingestion ───────────────────────────────────────────────────────

  processSystemAudio(chunk: Buffer) {
    if (!this.systemStream || !this.systemSessionActive) {
      this.logger.warn('Received system audio chunk but no active session');
      return;
    }
    this.systemStream.write(chunk);
    // Forward to voice-orchestrator (system channel)
    this.forwardToPipecat(chunk, 'system');
  }

  processMicAudio(chunk: Buffer) {
    if (!this.micStream || !this.micSessionActive) {
      this.logger.warn('Received mic audio chunk but no active session');
      return;
    }
    this.micStream.write(chunk);
    // Forward to voice-orchestrator (mic channel)
    this.forwardToPipecat(chunk, 'mic');
  }

  // ─── Pipecat Monitor Forwarder ──────────────────────────────────────────────

  /**
   * Connects (and auto-reconnects) to the voice-orchestrator /ws-monitor endpoint.
   * The connection is purely outbound: we send binary PCM chunks, we never read.
   */
  private connectToPipecat(baseUrl: string) {
    // Cancel any pending reconnect timer
    if (this.pipecatReconnectTimer) {
      clearTimeout(this.pipecatReconnectTimer);
      this.pipecatReconnectTimer = null;
    }

    const url = `${baseUrl}/ws-monitor`;
    this.logger.log(`[Pipecat] Connecting to ${url}…`);

    const ws = new WebSocket(url);
    this.pipecatWs = ws;

    ws.on('open', () => {
      this.pipecatConnected = true;
      this.logger.log('[Pipecat] Connected to voice-orchestrator monitor ✓');
    });

    ws.on('close', (code: number, reason: Buffer) => {
      this.pipecatConnected = false;
      this.logger.warn(`[Pipecat] Connection closed (${code}: ${reason.toString()}). Reconnecting in 3 s…`);
      this.pipecatReconnectTimer = setTimeout(() => this.connectToPipecat(baseUrl), 3_000);
    });

    ws.on('error', (err: Error) => {
      this.logger.error(`[Pipecat] WebSocket error: ${err.message}`);
      // 'close' event will fire afterwards and trigger reconnect
    });

    // We are a send-only client — ignore any incoming messages
    ws.on('message', () => { /* intentionally ignored */ });
  }

  /**
   * Sends a raw PCM chunk to the Pipecat monitor WebSocket.
   * @param chunk  Raw PCM buffer (s16le, 16 kHz, mono).
   * @param label  'mic' | 'system' — used only for logging.
   */
  private forwardToPipecat(chunk: Buffer, label: 'mic' | 'system') {
    if (!this.pipecatWs || !this.pipecatConnected) return;
    try {
      (this.pipecatWs as any).send(chunk);
    } catch (err: any) {
      this.logger.warn(`[Pipecat] Failed to forward ${label} chunk: ${err?.message}`);
    }
  }

  /**
   * Gracefully closes the Pipecat WebSocket and cancels any pending reconnect.
   */
  private closePipecatConnection() {
    if (this.pipecatReconnectTimer) {
      clearTimeout(this.pipecatReconnectTimer);
      this.pipecatReconnectTimer = null;
    }
    if (this.pipecatWs) {
      this.pipecatWs.removeAllListeners();
      (this.pipecatWs as any).close();
      this.pipecatWs = null;
    }
    this.pipecatConnected = false;
    this.logger.log('[Pipecat] Monitor connection closed');
  }

  // ─── FFmpeg builder ───────────────────────────────────────────────────────

  /**
   * Builds an ffmpeg command that reads raw PCM from a PassThrough stream
   * and encodes it to MP3.
   *
   * Input format assumptions (adjust to match your client):
   *   - Format      : signed 16-bit PCM little-endian  (s16le)
   *   - Sample rate : 16 000 Hz
   *   - Channels    : 1 (mono)
   *
   * If your client sends WebM/Opus or another container, remove the
   * inputFormat / inputOptions and let ffmpeg auto-detect.
   */
  private buildFfmpegCommand(
    label: string,
    input: PassThrough,
    outputPath: string,
  ): FfmpegCommand {
    this.logger.log(`[${label}] Initializing ffmpeg pipeline → ${outputPath}`);

    const command = ffmpeg(input)
      // ── Input format ──────────────────────────────────────────────────────
      // Raw PCM s16le @ 16 000 Hz, mono.
      // Remove these two lines if the client sends a self-describing
      // container (WebM, Ogg, MP4…) so ffmpeg can auto-detect.
      .inputFormat('s16le')
      .inputOptions(['-ar 16000', '-ac 1'])
      // ── Output ────────────────────────────────────────────────────────────
      .audioCodec('libmp3lame')
      .audioBitrate('128k')
      .format('mp3');

    // Add volume boost for microphone if needed (e.g., 200% boost)
    if (label === 'mic') {
      command.audioFilters('volume=5.0');
    }

    command
      // ── Lifecycle hooks ───────────────────────────────────────────────────
      .on('start', (cmd: string) => {
        this.logger.log(`[${label}] ffmpeg started: ${cmd}`);
      })
      .on('error', (err: Error, _stdout: string, stderr: string) => {
        // EOF is expected when the PassThrough is closed normally
        if (
          err.message.includes('End of file') ||
          err.message.includes('EPIPE') ||
          err.message.includes('signal')
        ) {
          this.logger.log(`[${label}] ffmpeg stream closed (EOF)`);
        } else {
          this.logger.error(`[${label}] ffmpeg error: ${err.message}`, stderr);
        }
      })
      .on('end', () => {
        this.logger.log(`[${label}] ffmpeg finished writing ${outputPath}`);
        if (label === 'system') {
          this.systemFinished = true;
        } else if (label === 'mic') {
          this.micFinished = true;
        }
        this.checkAndMerge();
      });

    command.save(outputPath);
    return command;
  }

  private checkAndMerge() {
    if (this.systemFinished && this.micFinished) {
      this.logger.log('Both audio files are ready, starting merge...');
      this.mergeAudioFiles();
    }
  }

  private mergeAudioFiles() {
    const systemPath = path.join(OUTPUT_DIR, 'system.mp3');
    const micPath = path.join(OUTPUT_DIR, 'audio.mp3');
    const combinedPath = path.join(OUTPUT_DIR, 'combined.mp3');

    // Wait 1 second to ensure files are fully written and released
    setTimeout(() => {
      if (!fs.existsSync(systemPath) || !fs.existsSync(micPath)) {
        this.logger.warn(
          `Merge aborted: missing file(s). System: ${fs.existsSync(systemPath)}, Mic: ${fs.existsSync(micPath)}`,
        );
        return;
      }

      this.logger.log(`[Merge] Mixing ${systemPath} and ${micPath} → ${combinedPath}`);

      ffmpeg()
        .input(systemPath)
        .input(micPath)
        .complexFilter([
          {
            filter: 'amix',
            options: { inputs: 2, duration: 'longest', weights: '1 1' },
          },
        ])
        .audioCodec('libmp3lame')
        .audioBitrate('128k')
        .on('start', (cmd: string) => {
          this.logger.log(`[Merge] ffmpeg started: ${cmd}`);
        })
        .on('error', (err: Error) => {
          this.logger.error(`[Merge] ffmpeg error: ${err.message}`);
        })
        .on('end', () => {
          this.logger.log(`[Merge] ffmpeg finished writing ${combinedPath}`);
          // Reset flags to avoid re-triggering if one stream restarts
          this.systemFinished = false;
          this.micFinished = false;
        })
        .save(combinedPath);
    }, 1000);
  }
}