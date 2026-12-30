import java.io.Serializable;
import java.math.BigDecimal;
import java.rmi.*;
import java.rmi.registry.LocateRegistry;
import java.rmi.server.UnicastRemoteObject;
import java.util.*;

public class RegistryFixture {
    public enum State { OPEN, CLOSED }

    public static final class Order implements Serializable {
        public String id;
        public State state;
        public BigDecimal amount;
        public List<Integer> lines;
    }

    public interface Orders extends Remote {
        Order find(Order order) throws RemoteException;
        String find(String id) throws RemoteException;
        void update(int id) throws RemoteException;
        List<String> unexpected() throws RemoteException;
        Object unsafe() throws RemoteException;
    }

    static final class UnknownList extends ArrayList<String> {}

    static class Service implements Orders {
        public Order find(Order order) {
            order.amount = order.amount.add(BigDecimal.ONE);
            return order;
        }

        public String find(String id) throws RemoteException {
            if (id.equals("error")) throw new RemoteException("private backend detail");
            return "Found " + id;
        }

        public void update(int id) {
            System.out.println("updated " + id);
        }

        public List<String> unexpected() {
            return new UnknownList();
        }

        public Object unsafe() { return null; }
    }

    public static void main(String[] args) throws Exception {
        System.setProperty("java.rmi.server.hostname", "127.0.0.1");
        var registry = LocateRegistry.createRegistry(Integer.parseInt(args[0]));
        registry.rebind("wrong", registry);
        var service = new Service();
        registry.rebind("orders", UnicastRemoteObject.exportObject(service, Integer.parseInt(args[1])));
        System.out.println("ready");
        System.in.read();
        System.exit(0);
    }
}
