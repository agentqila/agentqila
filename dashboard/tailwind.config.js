export default {
  content: ['./index.html', './src/**/*.{js,jsx}'],
  darkMode: 'class',
  theme: {
    extend: {
      colors: {
        cc: {
          bg: '#090d14',
          surface: '#111827',
          'surface-2': '#1a2332',
          border: '#1f2937',
          accent: '#06b6d4',
          'accent-hover': '#22d3ee',
          success: '#22c55e',
          warning: '#eab308',
          danger: '#ef4444',
          muted: '#6b7280',
          text: '#d1d5db',
          'text-bright': '#f3f4f6',
        }
      },
      animation: {
        'slide-in': 'slide-in 0.3s ease-out',
        'fade-in': 'fade-in 0.2s ease-out',
        'shimmer': 'shimmer 1.5s infinite',
      },
      keyframes: {
        'slide-in': {
          from: { transform: 'translateX(100%)', opacity: '0' },
          to: { transform: 'translateX(0)', opacity: '1' },
        },
        'fade-in': {
          from: { opacity: '0', transform: 'translateY(4px)' },
          to: { opacity: '1', transform: 'translateY(0)' },
        },
        shimmer: {
          '0%': { backgroundPosition: '-200% 0' },
          '100%': { backgroundPosition: '200% 0' },
        },
      }
    }
  },
  plugins: [],
}
