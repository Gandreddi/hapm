using MassTransit;

namespace ShippingService;

public record PaymentSettled(int OrderId);

public record ShipmentBooked(int OrderId);

public class PaymentSettledConsumer : IConsumer<PaymentSettled>
{
    private readonly CarrierClient _carrier;

    public PaymentSettledConsumer(CarrierClient carrier) => _carrier = carrier;

    public async Task Consume(ConsumeContext<PaymentSettled> context)
    {
        await _carrier.Book(context.Message.OrderId);
        await context.Publish(new ShipmentBooked(context.Message.OrderId));
    }
}
