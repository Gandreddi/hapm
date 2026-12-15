using Dapper;
using Npgsql;

var builder = WebApplication.CreateBuilder(args);
builder.Services.AddHealthChecks();
builder.Services.AddOpenTelemetry();
builder.Services.AddHttpClient<BankClient>(c =>
{
    c.BaseAddress = new Uri(builder.Configuration["Bank:Url"]!);
    c.Timeout = TimeSpan.FromSeconds(5);
}).AddStandardResilienceHandler();

var app = builder.Build();
app.MapHealthChecks("/health/ready");

app.MapPost("/api/pay", async (PayRequest request, BankClient bank, NpgsqlConnection db) =>
{
    await bank.Charge(request);
    await db.ExecuteAsync("INSERT INTO payments (order_id, amount) VALUES (@OrderId, @Amount)", request);
    return Results.Ok();
});

app.Run();

public record PayRequest(int OrderId, decimal Amount);
