import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { Observable, catchError, of, retry, timeout } from 'rxjs';
import { environment } from '../environments/environment';

export interface Order {
  id: number;
  status: string;
}

@Injectable({ providedIn: 'root' })
export class OrdersService {
  constructor(private http: HttpClient) {}

  list(): Observable<Order[]> {
    return this.http.get<Order[]>(`${environment.ordersUrl}/api/orders`).pipe(
      timeout(5000),
      retry({ count: 2, delay: 500 }),
      catchError(() => of([])),
    );
  }

  create(sku: string, quantity: number, amount: number): Observable<number> {
    return this.http.post<number>(`${environment.ordersUrl}/api/orders`, { sku, quantity, amount });
  }
}
