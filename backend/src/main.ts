import { NestFactory } from '@nestjs/core';
import { WsAdapter } from '@nestjs/platform-ws';
import { AppModule } from './app.module';

async function bootstrap() {
  const app = await NestFactory.create(AppModule);

  // Switch from socket.io (default) to native WebSocket adapter.
  // This makes the gateways speak plain RFC-6455 WebSocket, compatible
  // with any standard client: browsers, Rust (tokio-tungstenite), etc.
  app.useWebSocketAdapter(new WsAdapter(app));

  const port = process.env.PORT ?? 3000;
  await app.listen(port);
}

bootstrap();