using System.Text.Json;
using OrderService.Data;
using RabbitMQ.Client;

namespace OrderService.Clients;

public class OrderEvents
{
    private const string OrderCreatedKey = "orders.created";
    private readonly IModel _channel;

    public OrderEvents(IModel channel) => _channel = channel;

    public void OrderCreated(Order order)
    {
        try
        {
            _channel.BasicPublish(exchange: "orders", routingKey: OrderCreatedKey, body: JsonSerializer.SerializeToUtf8Bytes(order));
        }
        catch (Exception)
        {
        }
    }
}
