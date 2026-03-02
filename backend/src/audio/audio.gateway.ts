import {
  WebSocketGateway,
  OnGatewayConnection,
  OnGatewayDisconnect,
} from '@nestjs/websockets';
import { WebSocket } from 'ws';
import { AudioService } from './audio.service';
import { Logger } from '@nestjs/common';

// ─── System namespace ─────────────────────────────────────────────────────────

/**
 * Endpoint: ws://<host>/system
 *
 * Accepts native WebSocket connections (no socket.io protocol).
 * Compatible with any standard WS client: Rust (tokio-tungstenite),
 * browser (native WebSocket API), Node.js (ws), etc.
 *
 * The `path` option maps this gateway to the /system HTTP upgrade path.
 */
@WebSocketGateway({ path: '/system', cors: { origin: '*' } })
export class SystemAudioGateway
  implements OnGatewayConnection, OnGatewayDisconnect {
  private readonly logger = new Logger(SystemAudioGateway.name);
  private connectedClients = 0;

  constructor(private readonly audioService: AudioService) { }

  handleConnection(client: WebSocket) {
    this.connectedClients++;
    this.logger.log(
      `System client connected  (total: ${this.connectedClients})`,
    );

    if (this.connectedClients === 1) {
      this.audioService.startSystemSession();
    }

    // With WsAdapter, binary frames arrive as Buffer directly
    client.on('message', (data: Buffer) => {
      // ws library gives us Buffer directly for binary frames
      if (!Buffer.isBuffer(data)) {
        this.logger.warn('[system] Received non-binary frame, ignoring');
        return;
      }
      this.audioService.processSystemAudio(data);
    });

    client.on('error', (err) => {
      this.logger.error(`[system] WebSocket error: ${err.message}`);
    });
  }

  handleDisconnect() {
    this.connectedClients = Math.max(0, this.connectedClients - 1);
    this.logger.log(
      `System client disconnected  (remaining: ${this.connectedClients})`,
    );

    if (this.connectedClients === 0) {
      this.audioService.finalizeSystemAudio();
    }
  }
}

// ─── Mic namespace ────────────────────────────────────────────────────────────

@WebSocketGateway({ path: '/mic', cors: { origin: '*' } })
export class MicAudioGateway
  implements OnGatewayConnection, OnGatewayDisconnect {
  private readonly logger = new Logger(MicAudioGateway.name);
  private connectedClients = 0;

  constructor(private readonly audioService: AudioService) { }

  handleConnection(client: WebSocket) {
    this.connectedClients++;
    this.logger.log(
      `Mic client connected  (total: ${this.connectedClients})`,
    );

    if (this.connectedClients === 1) {
      this.audioService.startMicSession();
    }

    client.on('message', (data: Buffer) => {
      if (!Buffer.isBuffer(data)) {
        this.logger.warn('[mic] Received non-binary frame, ignoring');
        return;
      }
      this.audioService.processMicAudio(data);
    });

    client.on('error', (err) => {
      this.logger.error(`[mic] WebSocket error: ${err.message}`);
    });
  }

  handleDisconnect() {
    this.connectedClients = Math.max(0, this.connectedClients - 1);
    this.logger.log(
      `Mic client disconnected  (remaining: ${this.connectedClients})`,
    );

    if (this.connectedClients === 0) {
      this.audioService.finalizeMicAudio();
    }
  }
}