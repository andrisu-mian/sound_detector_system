import { Module } from '@nestjs/common';
import { AppController } from './app.controller';
import { AppService } from './app.service';
import { AudioService } from './audio/audio.service';
import { SystemAudioGateway, MicAudioGateway } from './audio/audio.gateway';

@Module({
  imports: [],
  controllers: [AppController],
  providers: [AppService, AudioService, SystemAudioGateway, MicAudioGateway],
})
export class AppModule {}
