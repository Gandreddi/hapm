import { Component } from '@angular/core';
import { OrdersService } from './orders.service';

@Component({ selector: 'app-checkout', template: '<button (click)="buy()">Buy</button>' })
export class CheckoutComponent {
  constructor(private orders: OrdersService) {}

  buy(): void {
    this.orders.create('sku-1', 1, 10).subscribe();
  }
}
