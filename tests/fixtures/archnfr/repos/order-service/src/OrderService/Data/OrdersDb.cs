using Microsoft.EntityFrameworkCore;

namespace OrderService.Data;

public class Order
{
    public int Id { get; set; }
    public string Sku { get; set; } = "";
    public int Quantity { get; set; }
    public string Status { get; set; } = "new";
}

public record NewOrder(string Sku, int Quantity, decimal Amount);

public class OrdersDb : DbContext
{
    public OrdersDb(DbContextOptions<OrdersDb> options) : base(options) { }

    public DbSet<Order> Orders => Set<Order>();
}
