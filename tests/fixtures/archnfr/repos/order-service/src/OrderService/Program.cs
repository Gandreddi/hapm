using Microsoft.EntityFrameworkCore;
using OrderService.Clients;
using OrderService.Data;
using Serilog;

var builder = WebApplication.CreateBuilder(args);
builder.Host.UseSerilog();
builder.Services.AddControllers();
builder.Services.AddAuthentication().AddJwtBearer();
builder.Services.AddDbContext<OrdersDb>(o => o.UseSqlServer(builder.Configuration.GetConnectionString("Orders")));
builder.Services.AddHttpClient<PaymentClient>(c => c.BaseAddress = new Uri(builder.Configuration["Services:Payment"]!));
builder.Services.AddHttpClient<StockClient>(c =>
{
    c.BaseAddress = new Uri(builder.Configuration["Services:Stock"]!);
    c.Timeout = TimeSpan.FromSeconds(3);
});
builder.Services.AddSingleton<OrderEvents>();

var app = builder.Build();
app.UseAuthentication();
app.MapControllers();
app.Run();
