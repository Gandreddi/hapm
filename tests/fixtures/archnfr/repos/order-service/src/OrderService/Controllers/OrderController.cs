using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.EntityFrameworkCore;
using OrderService.Clients;
using OrderService.Data;

namespace OrderService.Controllers;

[ApiController]
[Authorize]
[Route("api/orders")]
public class OrderController : ControllerBase
{
    private readonly OrdersDb _db;
    private readonly PaymentClient _payments;
    private readonly StockClient _stock;
    private readonly OrderEvents _events;

    public OrderController(OrdersDb db, PaymentClient payments, StockClient stock, OrderEvents events)
    {
        _db = db;
        _payments = payments;
        _stock = stock;
        _events = events;
    }

    [HttpPost]
    public async Task<IActionResult> Create(NewOrder input)
    {
        if (!await _stock.Reserve(input.Sku, input.Quantity)) return Conflict();
        var order = new Order { Sku = input.Sku, Quantity = input.Quantity };
        _db.Orders.Add(order);
        await _db.SaveChangesAsync();
        await _payments.Pay(order.Id, input.Amount);
        order.Status = "paid";
        await _db.SaveChangesAsync();
        _events.OrderCreated(order);
        return Ok(order.Id);
    }

    [HttpGet]
    public async Task<IActionResult> List()
    {
        return Ok(await _db.Orders.ToListAsync());
    }

    [HttpGet("{id:int}")]
    public async Task<IActionResult> Get(int id)
    {
        var order = await _db.Orders.FirstOrDefaultAsync(o => o.Id == id);
        return order is null ? NotFound() : Ok(order);
    }
}
