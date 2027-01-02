@extends('layouts.shop')

@section('content')
    <h1>{{ $title }}</h1>
    @foreach ($items as $item)
        @include('cart.row', ['item' => $item])
    @endforeach
    @include('cart.total')
    @livewire('cart-counter')
    <a href="{{ route('checkout') }}">Pay</a>
@endsection
