import { Controller, Get, Post, Body, Logger } from '@nestjs/common';
import { AppService } from './app.service';

@Controller()
export class AppController {
  private readonly logger = new Logger(AppController.name);
  constructor(private readonly appService: AppService) {}

  @Get()
  getHello(): string {
    return this.appService.getHello();
  }

  @Post('webhook')
  handleWebhook(@Body() body: any) {
    this.logger.log('--- Received Webhook Event ---');
    this.logger.log(body);
    return { status: 'received' };
  }
}
