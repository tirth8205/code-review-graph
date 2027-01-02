Imports System.Collections.Generic

Namespace Shop
    Public Class Order
        Public Property Id As Integer
        Public Property Amount As Decimal
    End Class

    Public Class OrderBook
        Inherits Ledger

        Private ReadOnly _orders As New List(Of Order)

        Public Sub Add(ByVal order As Order)
            _orders.Add(order)
        End Sub

        Public Function Total() As Decimal
            Dim sum As Decimal = 0
            For Each order In _orders
                sum += order.Amount
            Next
            Return Trim(sum)
        End Function

        Private Function Trim(ByVal value As Decimal) As Decimal
            Return Math.Round(value, 2)
        End Function
    End Class
End Namespace
