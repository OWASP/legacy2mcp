object OrderWebModule: TOrderWebModule
  Actions = <
    item
      MethodType = mtGet
      Name = 'ListOrders'
      PathInfo = '/orders'
      OnAction = ListOrdersAction
    end
    item
      MethodType = mtPost
      Name = 'ShipOrder'
      PathInfo = '/orders/ship'
      OnAction = ShipOrderAction
    end>
  Height = 150
  Width = 215
end
