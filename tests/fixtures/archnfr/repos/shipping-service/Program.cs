using MassTransit;
using Polly;
using ShippingService;

var builder = Host.CreateApplicationBuilder(args);
builder.Services.AddHttpClient<CarrierClient>(c =>
{
    c.BaseAddress = new Uri("https://carrier.example.invalid");
    c.Timeout = Timeout.InfiniteTimeSpan;
}).AddTransientHttpErrorPolicy(p => p.WaitAndRetryAsync(5, _ => TimeSpan.FromSeconds(1)));
builder.Services.AddMassTransit(x =>
{
    x.AddConsumer<PaymentSettledConsumer>();
    x.UsingRabbitMq();
});
builder.Build().Run();
